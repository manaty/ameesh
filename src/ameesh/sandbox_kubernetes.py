# SPDX-License-Identifier: AGPL-3.0-only
"""Opt-in Kubernetes JobProvider; no runner hook or cluster discovery.

Kubeconfig is explicitly selected by Host.policy.sandbox. Static bearer tokens
and TLS client certificates are supported; executable credential plugins and
insecure TLS are refused. Secrets enter only through the per-turn callback,
never through JobSpec.argv. HTTP errors never include server bodies or URLs.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import math
import posixpath
import re
import os
import ssl
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib import error, parse, request

from .canon import (HostPolicy, SandboxPlacement, SANDBOX_COPY_IMAGE,
                    SANDBOX_RESERVED_MOUNTS, SANDBOX_VOLUME_PLACEHOLDER,
                    load_yaml)
from .sandbox_provider import (
    InvalidJob, Job, JobAlreadyExists, JobIdentity, JobNotFound, JobProvider,
    JobSpec, JobUIDConflict, ProviderForbidden, ProviderUnavailable,
    ResultUnavailable, phase_from_status,
)

MAX_LOG_BYTES = 65536
MAX_MESSAGE_BYTES = 4096
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: #9725 : sortie du pod consommateur (JSON base64 des trois fichiers bornés).
MAX_CONSUMER_BYTES = 16 * 1024 * 1024
#: #9725 : attente maximale du pod consommateur, en secondes.
CONSUMER_TIMEOUT = 120.0
#: #9725 : libellé qui réserve une paire de PVC (montage RWO).
LABEL_WORKSPACE = 'ameesh.dev/workspace-key'
READER_SUFFIX = '-reader'
FINALIZER = 'ameesh.dev/turn-secret'


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _private(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.getuid()):
            raise InvalidJob('credential file must be private and regular')
        raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise InvalidJob('credential file exceeds limit')
        return raw


def _time(value):
    if value is None:
        return None
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


class KubernetesJobProvider(JobProvider):
    """HTTP implementation. ``secrets(identity)`` returns prompt/relay_token.

    Requires Kubernetes >= 1.27 (batch.kubernetes.io/controller-uid labels).
    Embedded TLS keys briefly use 0600 files in a private TMPDIR directory
    for SSLContext.load_cert_chain; the directory is removed before return.

    The caller supplies the admitted turn duration separately because JobSpec
    deliberately contains no profile limits. A provider is scoped to one Host
    namespace/image/deadline/TTL; a mismatched spec is refused before any IO.
    No kubeconfig plugin is run and no ambient KUBECONFIG/proxy is consulted.

    Secret creation precedes Job creation, so a crash can leave an unowned
    Secret when no Job exists. Retrying create reuses that immutable Secret;
    the lifecycle integrator must call delete even for a cancelled intent
    with no observed Job. delete removes the named unowned Secret only on
    that explicit cancellation path. A Job finalizer protects the other crash
    window: get finishes ownership before TTL deletion can collect the Job.
    """

    def __init__(self, host, *, turn_seconds: int,
                 secrets: Callable[[JobIdentity], Mapping[str, str]], timeout=15,
                 workspace=None, consumer_timeout=CONSUMER_TIMEOUT):
        if (not isinstance(getattr(host, 'policy', None), HostPolicy)
                or not isinstance(host.policy.sandbox, SandboxPlacement)):
            raise InvalidJob('provider requires a typed Host sandbox placement')
        self.policy = host.policy.sandbox.to_dict()
        self.turn_seconds = turn_seconds
        if (isinstance(turn_seconds, bool) or not isinstance(turn_seconds, (int, float))
                or not math.isfinite(turn_seconds) or turn_seconds <= 0):
            raise InvalidJob('turn_seconds must be positive')
        self.secrets = secrets
        #: #9725 : racine locale des résultats relus (état de l'agent) et spool
        #: des bundles (état du mesh, partagé avec le relais). Les deux sont
        #: locaux à cet hôte ; sans racine, un builder est refusé avant toute IO.
        self.workspace = self._workspace_options(workspace)
        if (isinstance(consumer_timeout, bool) or not isinstance(consumer_timeout, (int, float))
                or not math.isfinite(consumer_timeout) or consumer_timeout <= 0):
            raise InvalidJob('consumer_timeout must be finite and positive')
        self.consumer_timeout = float(consumer_timeout)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise InvalidJob('timeout must be finite and positive')
        self.timeout = timeout
        try:
            path = Path(self.policy['kubeconfig'])
            if not path.is_absolute():
                raise InvalidJob('kubeconfig must be absolute')
            raw = _private(path)
            try:
                config = json.loads(raw)
            except ValueError:
                config = load_yaml(raw.decode())
            context_name = config.get('current-context')
            if not isinstance(context_name, str) or not context_name.strip():
                raise ProviderUnavailable('kubeconfig current-context is missing')
            context = self._named(config.get('contexts', []), context_name, 'context')
            cluster = self._named(config.get('clusters', []), context.get('cluster'), 'cluster')
            user = self._named(config.get('users', []), context.get('user'), 'user')
            if any(key in user for key in ('exec', 'auth-provider', 'username', 'password')):
                raise InvalidJob('unsupported kubeconfig credential mechanism')
            server = parse.urlsplit(cluster['server'])
            if (server.scheme != 'https' or not server.hostname or server.username
                    or server.password or server.query or server.fragment):
                raise InvalidJob('kubeconfig server must use HTTPS')
            if cluster.get('insecure-skip-tls-verify') or cluster.get('proxy-url'):
                raise InvalidJob('insecure TLS and proxy-url are unsupported')
            self.server = cluster['server'].rstrip('/')
            tls = ssl.create_default_context()
            ca = self._material(cluster, 'certificate-authority', path.parent)
            if ca:
                tls.load_verify_locations(cadata=ca.decode())
            cert = self._material(user, 'client-certificate', path.parent)
            key = self._material(user, 'client-key', path.parent, private=True)
            if bool(cert) != bool(key):
                raise InvalidJob('client certificate and key must be paired')
            if cert:
                with tempfile.TemporaryDirectory(prefix='ameesh-kube-tls-') as directory:
                    cert_path, key_path = Path(directory) / 'cert', Path(directory) / 'key'
                    for target, content in ((cert_path, cert), (key_path, key)):
                        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, 'wb') as output:
                            output.write(content)
                    tls.load_cert_chain(cert_path, key_path)
            token = user.get('token', '')
            if user.get('tokenFile'):
                token = _private(path.parent / user['tokenFile']).decode().strip()
            if not isinstance(token, str) or '\n' in token or '\r' in token:
                raise InvalidJob('invalid bearer credential')
            if not token and not cert:
                raise InvalidJob('kubeconfig requires a token or client certificate')
            self._token = token
            self._opener = request.build_opener(request.ProxyHandler({}),
                                                request.HTTPSHandler(context=tls), _NoRedirect())
        except (InvalidJob, ProviderUnavailable):
            raise
        except Exception:
            raise InvalidJob('invalid or unreadable kubeconfig') from None

    @staticmethod
    def _named(entries, name, key):
        found = [entry[key] for entry in entries if entry.get('name') == name]
        if len(found) != 1:
            raise ProviderUnavailable('kubeconfig current-context references do not resolve uniquely')
        return found[0]

    @staticmethod
    def _material(value, field, directory, private=False):
        if field + '-data' in value:
            return base64.b64decode(value[field + '-data'], validate=True)
        if field in value:
            path = directory / value[field]
            return _private(path) if private else path.read_bytes()
        return None

    @staticmethod
    def _workspace_options(workspace):
        """#9725 : racines locales du résultat/du spool, jamais un chemin relatif."""
        if workspace is None:
            return None
        if not isinstance(workspace, Mapping):
            raise InvalidJob('workspace options must be a mapping')
        values = {}
        for key in ('root', 'spool'):
            value = workspace.get(key)
            if value is None and key == 'spool':
                values[key] = ''
                continue
            if (not isinstance(value, str) or not value or '\x00' in value
                    or not os.path.isabs(value) or os.path.normpath(value) != value):
                raise InvalidJob('workspace %s must be a normalized absolute path' % key)
            values[key] = value
        return values

    def _call(self, method, path, body=None, *, limit=MAX_RESPONSE_BYTES, raw=False):
        headers = {'Accept': 'application/json'}
        if self._token:
            headers['Authorization'] = 'Bearer ' + self._token
        if body is not None:
            headers['Content-Type'] = ('application/merge-patch+json' if method == 'PATCH'
                                       else 'application/json')
        req = request.Request(self.server + path,
                              data=None if body is None else json.dumps(body).encode(),
                              headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                content = response.read(limit if raw else limit + 1)
                if not raw and len(content) > limit:
                    raise ProviderUnavailable('Kubernetes response exceeds limit')
                if raw:
                    return content
                value = json.loads(content)
                if not isinstance(value, dict):
                    raise ProviderUnavailable('invalid Kubernetes response')
                return value
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            exception = {401: ProviderForbidden, 403: ProviderForbidden,
                         404: JobNotFound, 409: JobAlreadyExists}.get(code, ProviderUnavailable)
            raise exception('Kubernetes HTTP %d' % code) from None
        except (OSError, ValueError, error.URLError):
            raise ProviderUnavailable('Kubernetes request failed') from None

    def _path(self, namespace, resource='jobs', name=None):
        if namespace != self.policy['namespace']:
            raise InvalidJob('namespace differs from Host policy')
        if name is not None and (not isinstance(name, str) or not re.fullmatch(
                r'[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?', name)):
            raise InvalidJob('invalid Kubernetes resource name')
        prefix = '/apis/batch/v1' if resource == 'jobs' else '/api/v1'
        path = prefix + '/namespaces/' + parse.quote(namespace, safe='') + '/' + resource
        return path if name is None else path + '/' + parse.quote(name, safe='')

    def _pods(self, value):
        meta = value['metadata']
        path = self._path(meta['namespace'], 'pods')
        selector = 'batch.kubernetes.io/controller-uid=' + meta['uid']
        result = self._call('GET', path + '?' + parse.urlencode({'labelSelector': selector}))
        return [pod for pod in result['items'] if any(
            owner.get('uid') == meta['uid'] and owner.get('kind') == 'Job'
            for owner in pod['metadata'].get('ownerReferences', []))]

    def _safe_output(self, value, content):
        """Bad workload output is terminal data, never a transport failure.

        The prompt may legitimately be quoted in a result. Only the relay
        credential is withheld. A missing or malformed Secret neutralizes
        output. Transport and authorization failures propagate so the
        supervisor can retry without discarding a successful result.
        """
        if not content:
            return ''
        meta = value['metadata']
        try:
            secret = self._call('GET', self._path(meta['namespace'], 'secrets', meta['name']))
            token = base64.b64decode(secret['data']['relay_token'], validate=True).decode()
        except (JobNotFound, ValueError, KeyError, TypeError):
            return ''
        return '' if not token or token in content else content

    def _observe(self, value):
        meta, status = value['metadata'], value.get('status', {})
        message = ''
        if phase_from_status(status) in ('Succeeded', 'Failed'):
            pods = self._pods(value)
            if len(pods) == 1:
                for container in pods[0].get('status', {}).get('containerStatuses', []):
                    if container.get('name') == 'turn':
                        message = container.get('state', {}).get('terminated', {}).get('message', '')
            if not isinstance(message, str) or len(message.encode()) > MAX_MESSAGE_BYTES:
                message = ''
        message = self._safe_output(value, message)
        return Job(namespace=meta['namespace'], name=meta['name'], uid=meta['uid'],
                   labels=meta.get('labels', {}), phase=phase_from_status(status),
                   image=value['spec']['template']['spec']['containers'][0]['image'],
                   created_at=_time(meta['creationTimestamp']), started_at=_time(status.get('startTime')),
                   completed_at=_time(status.get('completionTime')), message=message,
                   deletion_timestamp=_time(meta.get('deletionTimestamp')))

    @staticmethod
    def _identity(namespace, labels):
        try:
            return JobIdentity(labels['ameesh.dev/turn-id'], labels['ameesh.dev/agent'],
                               int(labels['ameesh.dev/epoch']), labels['ameesh.dev/placement'],
                               labels['ameesh.dev/profile'], namespace)
        except (ValueError, KeyError, TypeError):
            raise JobUIDConflict('invalid turn Secret identity') from None

    def _attach_secret(self, value):
        """Finish the create crash window before removing our Job finalizer."""
        meta = value['metadata']
        if FINALIZER not in meta.get('finalizers', []):
            return
        path = self._path(meta['namespace'], 'secrets', meta['name'])
        secret = self._call('GET', path)
        smeta = secret['metadata']
        if smeta.get('labels') != meta.get('labels'):
            raise JobUIDConflict('Secret identity differs')
        owners = smeta.get('ownerReferences', [])
        if owners and not any(owner.get('uid') == meta['uid'] for owner in owners):
            raise JobUIDConflict('Secret belongs to another Job')
        self._call('PATCH', path, {'metadata': {'uid': smeta['uid'], 'resourceVersion': smeta['resourceVersion'],
            'ownerReferences': [{'apiVersion': 'batch/v1', 'kind': 'Job', 'name': meta['name'],
                                 'uid': meta['uid'], 'controller': True}]}})
        # The Job status may have moved between the create response and this
        # patch (the controller writes status immediately), so the create
        # response's resourceVersion is stale on a real cluster. Re-read the
        # Job and fence the finalizer removal on its current version.
        current = self._call('GET', self._path(meta['namespace'], name=meta['name']))
        current_meta = current['metadata']
        if current_meta.get('uid') != meta['uid']:
            raise JobUIDConflict('Job identity differs')
        self._call('PATCH', self._path(meta['namespace'], name=meta['name']),
                   {'metadata': {'uid': current_meta['uid'],
                                 'resourceVersion': current_meta['resourceVersion'],
                                 'finalizers': [f for f in current_meta.get('finalizers', [])
                                                if f != FINALIZER]}})

    @staticmethod
    def _volume_claim(volume, label):
        """#9724 : forme défensive d'un PVC de la politique de l'hôte."""
        if not isinstance(volume, Mapping):
            raise InvalidJob('builder requires a %s volume mapping' % label)
        claim = volume.get('claim')
        if (not isinstance(claim, str) or not claim or len(claim) > 253
                or not re.fullmatch(r'[a-z0-9]([-a-z0-9.]*[a-z0-9])?', claim)):
            raise InvalidJob('invalid %s volume claim' % label)
        mount = volume.get('mount_path')
        if (not isinstance(mount, str) or not re.fullmatch(r'/[A-Za-z0-9._/-]+', mount)
                or any(part in ('', '.', '..') for part in mount.split('/')[1:])):
            raise InvalidJob('invalid %s mount path' % label)
        for reserved in SANDBOX_RESERVED_MOUNTS:
            # The mount must not cover the reserved path, sit below it, or be
            # one of its parents (a parent would shadow the turn copy/scratch).
            if (mount == reserved or mount.startswith(reserved + '/')
                    or reserved.startswith(mount + '/')):
                raise InvalidJob('invalid %s mount path' % label)
        return claim, mount

    @staticmethod
    def _volume_sub_path(volume, turn_id, label):
        """#9724 : remplace `{turn_id}` et refuse toute sortie du volume."""
        raw = volume.get('sub_path')
        if (not isinstance(raw, str) or SANDBOX_VOLUME_PLACEHOLDER not in raw
                or not isinstance(turn_id, str) or not turn_id):
            raise InvalidJob('invalid %s volume subPath' % label)
        sub = raw.replace(SANDBOX_VOLUME_PLACEHOLDER, turn_id)
        if (sub.startswith('/') or not re.fullmatch(r'[A-Za-z0-9._/-]+', sub)
                or any(part in ('', '.', '..') for part in sub.split('/'))):
            raise InvalidJob('invalid %s volume subPath' % label)
        return sub

    def _builder_input(self, spec, material):
        """#9725 : le Job builder ne lit son scope/URL que dans l'entrée admise.

        L'entrée est le document privé déjà remis par le coureur (Secret) : le
        provider n'invente ni le dépôt, ni le head, ni l'URL du bundle.  Une
        valeur absente ou hors forme refuse le Job avant toute IO.
        """
        if not isinstance(material, Mapping):
            raise InvalidJob('turn Secret material must be a mapping')
        try:
            value = json.loads(material.get('prompt') or '')
        except (TypeError, ValueError):
            raise InvalidJob('builder job input is not JSON') from None
        if not isinstance(value, dict) or value.get('schema') != 'ameesh-sandbox-job/1':
            raise InvalidJob('builder job input has an unexpected schema')
        if value.get('turn_id') != spec.identity.turn_id:
            raise InvalidJob('builder job input names another turn')
        scope = value.get('scope')
        if not isinstance(scope, dict) or scope.get('schema') != 'ameesh-sandbox-scope/1':
            raise InvalidJob('builder job input has no admitted scope')
        repository = scope.get('repository')
        head = scope.get('head')
        if (not isinstance(repository, str)
                or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)):
            raise InvalidJob('builder scope has no repository')
        if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head):
            raise InvalidJob('builder scope has no admitted head')
        url = value.get('workspace_url')
        if not isinstance(url, str):
            raise InvalidJob('builder job input has no workspace URL')
        parts = parse.urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or not parts.path.endswith('/workspace/%s/bundle' % spec.identity.turn_id)):
            raise InvalidJob('builder workspace URL is not turn-scoped')
        return {'scope': scope, 'workspace_url': url}

    def _builder_volumes(self, spec, job_input):
        """#9725 : monte les PVC du workspace et du résultat, et le producteur.

        L'init `workspace-producer` (image du tour, qui sait déjà faire du git)
        télécharge le bundle du head admis, le vérifie, clone et détache le
        head ; le conteneur du tour ne voit que le sous-dossier du tour.  Le
        consommateur ne monte que le PVC de résultat, après le Job.
        """
        workspace = self.policy.get('workspace')
        result = self.policy.get('result')
        ws_claim, ws_mount = self._volume_claim(workspace, 'workspace')
        res_claim, res_mount = self._volume_claim(result, 'result')
        ws_sub = self._volume_sub_path(workspace, spec.identity.turn_id, 'workspace')
        res_sub = self._volume_sub_path(result, spec.identity.turn_id, 'result')
        if (ws_mount == res_mount or ws_mount.startswith(res_mount + '/')
                or res_mount.startswith(ws_mount + '/')):
            raise InvalidJob('builder workspace and result mounts overlap')
        if ws_sub == res_sub:
            raise InvalidJob('builder workspace and result subPaths must differ')
        from . import sandbox_workspace
        head = job_input['scope']['head']
        repository = job_input['scope']['repository']
        producer_env = [
            {'name': 'AMEESH_WORKSPACE_HEAD', 'value': head},
            {'name': 'AMEESH_WORKSPACE_REPOSITORY', 'value': repository},
            {'name': 'AMEESH_WORKSPACE_BUNDLE_URL', 'value': job_input['workspace_url']},
            {'name': 'AMEESH_WORKSPACE_MAX_BYTES',
             'value': str(sandbox_workspace.MAX_BUNDLE_BYTES)},
            {'name': 'AMEESH_WORKSPACE_TARGET',
             'value': posixpath.join('/workspace-root', ws_sub)},
            {'name': 'AMEESH_RESULT_TARGET',
             'value': posixpath.join('/result-root', res_sub)},
            {'name': 'AMEESH_SECRET_DIR', 'value': '/secret'},
        ]
        key = hashlib.sha256((ws_claim + '\x00' + res_claim).encode()).hexdigest()[:16]
        return {
            'key': key,
            'label': {LABEL_WORKSPACE: key},
            'volumes': [
                {'name': 'workspace',
                 'persistentVolumeClaim': {'claimName': ws_claim}},
                {'name': 'result',
                 'persistentVolumeClaim': {'claimName': res_claim}},
                {'name': 'workspace-tmp', 'emptyDir': {}}],
            'mounts': [
                {'name': 'workspace', 'mountPath': ws_mount, 'subPath': ws_sub},
                {'name': 'result', 'mountPath': res_mount, 'subPath': res_sub}],
            'env': [
                {'name': 'AMEESH_WORKSPACE', 'value': ws_mount},
                {'name': 'AMEESH_RESULT_DIR', 'value': res_mount}],
            'producer': {
                'name': 'workspace-producer', 'image': spec.image,
                'command': ['/bin/sh', '-c', sandbox_workspace.PRODUCER_SCRIPT],
                'env': producer_env,
                'volumeMounts': [
                    {'name': 'workspace', 'mountPath': '/workspace-root'},
                    {'name': 'result', 'mountPath': '/result-root'},
                    {'name': 'workspace-tmp', 'mountPath': '/tmp'},
                    {'name': 'turn-secret', 'mountPath': '/secret', 'readOnly': True}],
            },
            'result': {'claim': res_claim, 'sub_path': res_sub},
        }

    def _document(self, spec, builder=None):
        """Build the Job document without any IO.

        ``builder`` is the dict returned by :meth:`_builder_volumes` for a
        mediated builder, or None for a reviewer. A builder adds the workspace
        producer init container and the two PVC subPath mounts; a reviewer
        keeps exactly the #9716 manifest.
        """
        identity = spec.identity
        hardening = {'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                     'allowPrivilegeEscalation': False,
                     'capabilities': {'drop': ['ALL']}}
        # The Codex container never mounts the turn Secret: a Kubernetes Secret
        # volume is read-only, so the entrypoint could not remove the bearer
        # before Codex starts. An init container copies prompt and token into a
        # memory-backed emptyDir owned by the container user, with 0600 files in
        # a 0700 directory; only that copy is mounted in the Codex container
        # (#9716, security B on #9666).
        #
        # The copy image is its own policy field: the tour image can be
        # distroless (the kind witness has no /bin/sh nor coreutils), so the
        # copy is Python and the image is digest-pinned. The uid/gid/fsGroup are
        # policy fields too (the witness runs 65532, the Contoso image appuser 1000),
        # never a guess about one image.
        copy_script = (
            "import os, shutil\n"
            "os.makedirs('/work/turn', mode=0o700, exist_ok=True)\n"
            "for name in ('prompt', 'relay_token'):\n"
            "    shutil.copyfile('/secret/' + name, '/work/turn/' + name)\n"
            "    os.chmod('/work/turn/' + name, 0o600)\n"
            "os.chmod('/work/turn', 0o700)\n")
        # #9725 : un constructeur médié monte son workspace et son répertoire
        # de résultat, deux PVC de la politique de l'hôte, sous un subPath
        # propre au tour. L'init `workspace-producer` (image du tour) clone le
        # head admis dans le PVC ; le conteneur du tour ne monte que ces
        # sous-dossiers. Un relecteur garde exactement le manifeste #9716.
        copy_image = self.policy.get('copy_image') or SANDBOX_COPY_IMAGE
        run_as_user = self.policy.get('run_as_user', 65532)
        run_as_group = self.policy.get('run_as_group', 65532)
        fs_group = self.policy.get('fs_group', 65532)
        turn_copy = {'name': 'turn-copy', 'image': copy_image,
                     'securityContext': dict(hardening),
                     'command': ['/usr/bin/python3', '-c', copy_script],
                     'volumeMounts': [{'name': 'turn-secret', 'mountPath': '/secret',
                                       'readOnly': True},
                                      {'name': 'turn', 'mountPath': '/work'}]}
        container = {'name': 'turn', 'image': spec.image,
                     'securityContext': dict(hardening),
                     'volumeMounts': [{'name': 'turn', 'mountPath': '/run/ameesh/turn',
                                       'subPath': 'turn'},
                                      {'name': 'scratch', 'mountPath': '/tmp'}],
                     'terminationMessagePath': '/dev/termination-log',
                     'terminationMessagePolicy': 'File'}
        if builder is not None:
            container['volumeMounts'] += builder['mounts']
        if spec.argv:
            container['command'] = list(spec.argv)
        env = []
        if spec.harness != 'codex':
            # The image is external and may carry several harnesses; the
            # admitted tier selected this one before the Job existed. The
            # default Codex path stays env-free (no native credential leaks
            # into the manifest, #9579).
            env.append({'name': 'AMEESH_HARNESS', 'value': spec.harness})
        if builder is not None:
            env += builder['env']
        if env:
            container['env'] = env
        labels = dict(identity.labels)
        init_containers = [turn_copy]
        volumes = [
            {'name': 'turn-secret', 'secret': {'secretName': identity.name,
                                              'defaultMode': 0o444}},
            {'name': 'turn', 'emptyDir': {'medium': 'Memory'}},
            {'name': 'scratch', 'emptyDir': {}}]
        if builder is not None:
            # Le producteur ne partage ni /tmp ni le Secret du tour avec le
            # conteneur Codex : il n'écrit que le checkout et le dossier de
            # résultat, son jeton meurt avec le pod.
            producer = dict(builder['producer'])
            producer['securityContext'] = dict(hardening)
            init_containers.insert(0, producer)
            labels.update(builder['label'])
            volumes += builder['volumes']
        value = {'apiVersion': 'batch/v1', 'kind': 'Job',
                 'metadata': {'name': identity.name, 'labels': labels,
                              'finalizers': [FINALIZER]},
                 'spec': {'backoffLimit': 0, 'activeDeadlineSeconds': spec.active_deadline_seconds,
                          'ttlSecondsAfterFinished': spec.ttl_seconds_after_finished,
                          'template': {'metadata': {'labels': dict(labels)}, 'spec': {
                              'restartPolicy': 'Never', 'automountServiceAccountToken': False,
                              # The init container is non-root and creates
                              # the writable copy; the emptyDir root is
                              # root-owned by default, so the pod uses the
                              # policy identity and a matching fsGroup. Without
                              # it mkdir fails EACCES (#9716, review cx2).
                              'securityContext': {
                                  'seccompProfile': {'type': 'RuntimeDefault'},
                                  'runAsUser': run_as_user,
                                  'runAsGroup': run_as_group,
                                  'fsGroup': fs_group},
                              'initContainers': init_containers,
                              'containers': [container], 'volumes': volumes}}}}
        return value

    def _refuse_busy(self, spec, builder):
        """#9725 : un PVC RWO ne porte qu'un Job à la fois (retryable)."""
        identity = spec.identity
        selector = '%s=%s' % (LABEL_WORKSPACE, builder['key'])
        path = self._path(identity.namespace) + '?' + parse.urlencode(
            {'labelSelector': selector})
        for item in self._call('GET', path).get('items') or ():
            meta = item.get('metadata') or {}
            if meta.get('name') == identity.name or meta.get('deletionTimestamp'):
                continue
            raise ProviderUnavailable('workspace-busy', code='workspace-busy')

    def create(self, spec):
        if not isinstance(spec, JobSpec):
            raise InvalidJob('create requires JobSpec')
        identity = spec.identity
        defaults = self.policy['job']
        if (self.policy.get('provider') != 'kubernetes' or spec.image != self.policy['image']
                or spec.active_deadline_seconds != defaults['activeDeadlineSeconds']
                or spec.ttl_seconds_after_finished != defaults['ttlSecondsAfterFinished']
                or spec.active_deadline_seconds <= self.turn_seconds
                or defaults['backoffLimit'] != 0
                or defaults['automountServiceAccountToken'] is not False):
            raise InvalidJob('JobSpec differs from admitted Host limits')
        # #9725 : sans racine locale préparée, un builder est refusé avant
        # toute IO : le pod ne doit jamais démarrer sur un workspace vide.
        if spec.role == 'builder' and self.workspace is None:
            raise InvalidJob('builder requires a prepared workspace (#9725)')
        path = self._path(identity.namespace)
        if self.get(identity.namespace, identity.name) is not None:
            raise JobAlreadyExists(name=identity.name)
        material = self.secrets(identity)
        builder = None
        if spec.role == 'builder':
            builder = self._builder_volumes(spec, self._builder_input(spec, material))
            self._refuse_busy(spec, builder)
        expected = {'prompt', 'relay_token'}
        if builder is not None:
            expected.add('workspace_token')
        if (set(material) != expected
                or any(not isinstance(v, str) or not v for v in material.values())):
            raise InvalidJob('turn Secret requires %s' % ', '.join(sorted(expected)))
        if any(value in argument for value in material.values() for argument in spec.argv):
            raise InvalidJob('turn secret appears in argv')
        labels = dict(identity.labels)
        if builder is not None:
            labels.update(builder['label'])
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'immutable': True, 'type': 'Opaque',
                  'metadata': {'name': identity.name, 'labels': labels},
                  'data': {k: base64.b64encode(v.encode()).decode() for k, v in material.items()}}
        spath = self._path(identity.namespace, 'secrets')
        try:
            self._call('POST', spath, secret)
        except JobAlreadyExists:
            if self.get(identity.namespace, identity.name) is not None:
                raise JobAlreadyExists(name=identity.name) from None
            previous = self._call('GET', spath + '/' + identity.name)
            if (previous['metadata'].get('labels') != labels
                    or previous.get('data') != secret['data']
                    or previous['metadata'].get('ownerReferences')):
                raise JobUIDConflict('turn Secret conflict') from None
        value = self._document(spec, builder)
        created = self._call('POST', path, value)
        self._attach_secret(created)
        return self._observe(created)

    def get(self, namespace, name):
        try:
            value = self._call('GET', self._path(namespace, name=name))
        except JobNotFound:
            return None
        self._attach_secret(value)
        return self._observe(value)

    def list(self, namespace, labels=None):
        if labels is not None and (not isinstance(labels, Mapping) or any(
                not isinstance(k, str) or not isinstance(v, str)
                or not re.fullmatch(r'[A-Za-z0-9./_-]+', k)
                or not re.fullmatch(r'[A-Za-z0-9_.-]*', v)
                for k, v in labels.items())):
            raise InvalidJob('invalid label selector')
        selector = ','.join('%s=%s' % pair for pair in sorted((labels or {}).items()))
        path = self._path(namespace) + '?' + parse.urlencode({'labelSelector': selector})
        jobs = self._call('GET', path)['items']
        return sorted((self._observe(value) for value in jobs), key=lambda job: job.name)

    def logs(self, namespace, name):
        value = self._call('GET', self._path(namespace, name=name))
        pods = self._pods(value)
        if not pods:
            return ''
        if len(pods) != 1:
            return ''
        path = self._path(namespace, 'pods', pods[0]['metadata']['name']) + '/log?'
        path += parse.urlencode({'container': 'turn', 'limitBytes': MAX_LOG_BYTES + 1})
        content = self._call('GET', path, limit=MAX_LOG_BYTES + 1, raw=True)
        if len(content) > MAX_LOG_BYTES:
            # A bounded nonsecret sentinel follows the fake-provider contract:
            # S4b refuses it as 'missing' on this step, rather than retrying.
            return ' ' * (MAX_LOG_BYTES + 1)
        try:
            text = content.decode('utf-8')
        except UnicodeError:
            return ''
        return self._safe_output(value, text)

    def _reader_pod(self, spec, builder, node):
        identity = spec.identity
        from . import sandbox_workspace
        run_as_user = self.policy.get('run_as_user', 65532)
        run_as_group = self.policy.get('run_as_group', 65532)
        fs_group = self.policy.get('fs_group', 65532)
        return {
            'apiVersion': 'v1', 'kind': 'Pod',
            'metadata': {'name': identity.name + READER_SUFFIX,
                         'labels': dict(identity.labels)},
            'spec': {
                'restartPolicy': 'Never',
                'automountServiceAccountToken': False,
                # RWO : le consommateur suit le pod du Job sur son nœud.
                'nodeName': node,
                'activeDeadlineSeconds': int(max(30, min(120, self.consumer_timeout))),
                'securityContext': {
                    'seccompProfile': {'type': 'RuntimeDefault'},
                    'runAsUser': run_as_user, 'runAsGroup': run_as_group,
                    'fsGroup': fs_group},
                'containers': [{
                    'name': 'workspace-reader',
                    'image': self.policy.get('copy_image') or SANDBOX_COPY_IMAGE,
                    'command': ['/usr/bin/python3', '-c',
                                sandbox_workspace.CONSUMER_SCRIPT],
                    'securityContext': {
                        'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                        'allowPrivilegeEscalation': False,
                        'capabilities': {'drop': ['ALL']}},
                    'env': [
                        {'name': 'AMEESH_RESULT_ROOT', 'value': '/result-root'},
                        {'name': 'AMEESH_RESULT_SUB', 'value': builder['result']['sub_path']},
                        {'name': 'AMEESH_RESULT_MAX', 'value': str(MAX_CONSUMER_BYTES)}],
                    'volumeMounts': [{'name': 'result', 'mountPath': '/result-root',
                                      'readOnly': True}]}],
                'volumes': [{'name': 'result', 'persistentVolumeClaim': {
                    'claimName': builder['result']['claim'], 'readOnly': True}}]},
        }

    def _delete_reader(self, namespace, name):
        try:
            self._call('DELETE', self._path(namespace, 'pods', name),
                       {'apiVersion': 'v1', 'kind': 'DeleteOptions',
                        'propagationPolicy': 'Background'})
        except (JobNotFound, JobAlreadyExists):
            pass

    def _pod_phase(self, namespace, name):
        try:
            value = self._call('GET', self._path(namespace, 'pods', name))
        except JobNotFound:
            raise ProviderUnavailable('workspace-reader-missing') from None
        phase = (value.get('status') or {}).get('phase')
        return phase if phase in ('Pending', 'Running', 'Succeeded', 'Failed') else 'Pending'

    def _reader_log(self, namespace, name):
        path = self._path(namespace, 'pods', name) + '/log?' + parse.urlencode(
            {'container': 'workspace-reader', 'limitBytes': MAX_CONSUMER_BYTES + 1})
        raw = self._call('GET', path, limit=MAX_CONSUMER_BYTES + 1, raw=True)
        if len(raw) > MAX_CONSUMER_BYTES:
            raise ResultUnavailable('workspace-result-too-large')
        return raw

    @staticmethod
    def _private_directory(path):
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
        if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ProviderUnavailable('workspace-result-directory')

    @staticmethod
    def _write_private(path, data):
        directory = os.path.dirname(path)
        fd, temporary = tempfile.mkstemp(prefix='.tmp-', dir=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)

    def _read_workspace_result(self, spec, job_input, raw):
        """Valide le JSON du consommateur et écrit les trois fichiers privés."""
        identity = spec.identity
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise ResultUnavailable('workspace-result-invalid') from None
        if not isinstance(value, dict) or value.get('schema') != 'ameesh-workspace-result/1':
            raise ResultUnavailable('workspace-result-invalid')
        meta = value.get('meta')
        status = value.get('status')
        diff = value.get('diff')
        if (not isinstance(meta, dict) or not isinstance(status, str)
                or not isinstance(diff, str)):
            raise ResultUnavailable('workspace-result-invalid')
        try:
            status_raw = base64.b64decode(status.encode('ascii'), validate=True)
            diff_raw = base64.b64decode(diff.encode('ascii'), validate=True)
        except (ValueError, UnicodeError):
            raise ResultUnavailable('workspace-result-invalid') from None
        from . import sandbox_workspace
        if (len(status_raw) > sandbox_workspace.MAX_STATUS_BYTES
                or len(diff_raw) > sandbox_workspace.MAX_DIFF_BYTES):
            raise ResultUnavailable('workspace-result-too-large')
        meta_raw = json.dumps(meta, sort_keys=True,
                              separators=(',', ':')).encode('utf-8')
        if len(meta_raw) > sandbox_workspace.MAX_META_BYTES:
            raise ResultUnavailable('workspace-result-too-large')
        scope = job_input['scope']
        if meta.get('schema') != 'ameesh-workspace-diff/1':
            raise ResultUnavailable('workspace-result-invalid')
        if (str(meta.get('repository') or '').lower() != scope['repository'].lower()
                or meta.get('base') != scope['head'] or meta.get('head') != scope['head']):
            raise ResultUnavailable('workspace-result-head')
        if not isinstance(meta.get('changed'), bool) or not isinstance(meta.get('truncated'), bool):
            raise ResultUnavailable('workspace-result-invalid')
        for field, actual in (('status_bytes', len(status_raw)),
                              ('diff_written_bytes', len(diff_raw))):
            value_seen = meta.get(field)
            if value_seen is not None and (type(value_seen) is not int or value_seen != actual):
                raise ResultUnavailable('workspace-result-invalid')
        root = self.workspace['root']
        self._private_directory(root)
        directory = os.path.join(root, identity.turn_id)
        self._private_directory(directory)
        self._write_private(os.path.join(directory, 'meta.json'), meta_raw)
        self._write_private(os.path.join(directory, 'status.txt'), status_raw)
        self._write_private(os.path.join(directory, 'diff.patch'), diff_raw)
        return {
            'schema': 'ameesh-workspace-result/1',
            'turn_id': identity.turn_id,
            'repository': scope['repository'],
            'head': scope['head'],
            'head_after': meta.get('head_after') if isinstance(meta.get('head_after'), str) else None,
            'changed': meta['changed'], 'truncated': meta['truncated'],
            'directory': directory,
            'status_bytes': len(status_raw), 'diff_bytes': len(diff_raw)}

    def consume(self, spec):
        """#9725 : relit le résultat du PVC après un Job builder réussi.

        Un pod court (image de copie, sans Secret, sans réseau ambiant, sur le
        même nœud que le Job pour le PVC RWO) imprime les trois fichiers en
        JSON borné ; l'hôte les valide (head, dépôt, tailles) et les écrit en
        0600.  Aucun jeton n'est nécessaire : le résultat est lu par l'hôte.
        """
        if not isinstance(spec, JobSpec) or spec.role != 'builder':
            raise InvalidJob('consume requires a builder JobSpec')
        if self.workspace is None:
            raise InvalidJob('builder requires a prepared workspace (#9725)')
        identity = spec.identity
        material = self.secrets(identity)
        job_input = self._builder_input(spec, material)
        builder = self._builder_volumes(spec, job_input)
        job_value = self._call('GET', self._path(identity.namespace, name=identity.name))
        if phase_from_status(job_value.get('status') or {}) != 'Succeeded':
            raise ProviderUnavailable('workspace-result-pending')
        pods = self._pods(job_value)
        if len(pods) != 1:
            raise ResultUnavailable('workspace-result-pod')
        node = (pods[0].get('spec') or {}).get('nodeName')
        if not isinstance(node, str) or not node:
            raise ResultUnavailable('workspace-result-node')
        name = identity.name + READER_SUFFIX
        document = self._reader_pod(spec, builder, node)
        path = self._path(identity.namespace, 'pods')
        try:
            self._call('POST', path, document)
        except JobAlreadyExists:
            self._delete_reader(identity.namespace, name)
            self._call('POST', path, document)
        finished = time.monotonic() + self.consumer_timeout
        try:
            while True:
                phase = self._pod_phase(identity.namespace, name)
                if phase == 'Succeeded':
                    return self._read_workspace_result(
                        spec, job_input, self._reader_log(identity.namespace, name))
                if phase == 'Failed':
                    raise ResultUnavailable('workspace-result-reader')
                if time.monotonic() >= finished:
                    raise ProviderUnavailable('workspace-result-timeout')
                time.sleep(0.25)
        finally:
            self._delete_reader(identity.namespace, name)

    def _discard_spool(self, labels):
        turn_id = labels.get('ameesh.dev/turn-id') if isinstance(labels, Mapping) else None
        if (self.workspace is None or not self.workspace.get('spool')
                or not isinstance(turn_id, str)):
            return
        from . import sandbox_workspace
        sandbox_workspace.discard(self.workspace['spool'], turn_id)

    def delete(self, namespace, name, *, uid=None):
        path = self._path(namespace, name=name)
        try:
            value = self._call('GET', path)
        except JobNotFound:
            # Explicit cancellation only: never sweep during get/list, because
            # another create may still be completing this exact turn.
            spath = self._path(namespace, 'secrets', name)
            try:
                secret = self._call('GET', spath)
                smeta = secret['metadata']
                labels = smeta.get('labels', {})
                identity = self._identity(namespace, labels)
                if identity.name != name:
                    raise JobUIDConflict('orphan Secret identity differs')
                self._discard_spool(labels)
                self._delete_reader(namespace, name + READER_SUFFIX)
                if smeta.get('ownerReferences') or uid is not None:
                    return False
                self._call('DELETE', spath, {'apiVersion': 'v1', 'kind': 'DeleteOptions',
                    'preconditions': {'uid': smeta['uid'],
                                      'resourceVersion': smeta['resourceVersion']}})
            except JobNotFound:
                pass
            except JobAlreadyExists:
                raise JobUIDConflict(name=name) from None
            return False
        if uid is not None and uid != value['metadata']['uid']:
            raise JobUIDConflict(name=name)
        self._discard_spool(value['metadata'].get('labels', {}))
        self._delete_reader(namespace, name + READER_SUFFIX)
        self._attach_secret(value)
        try:
            self._call('DELETE', path, {'apiVersion': 'v1', 'kind': 'DeleteOptions',
                       'propagationPolicy': 'Background',
                       'preconditions': {'uid': uid or value['metadata']['uid']}})
        except JobNotFound:
            return False
        except JobAlreadyExists:
            raise JobUIDConflict(name=name) from None
        return True
