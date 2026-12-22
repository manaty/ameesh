#!/bin/bash
set -eu
# Test fixture only. Refuse execution outside the explicitly acknowledged container.
if [[ ${AMEESH_11006_DISPOSABLE:-} != YES || ! -f /.dockerenv || $(cat /proc/1/comm) != systemd ]]; then
  echo 'Refuse: isolated disposable systemd container required' >&2
  exit 1
fi
runuser -u postgres -- createdb -h /var/run/postgresql ameesh
runuser -u postgres -- psql -h /var/run/postgresql -d ameesh -c 'CREATE EXTENSION pg_stat_statements' >/dev/null
cp /opt/source/source3392.py /usr/local/libexec/ameesh-p1-3392-source/source3392.py
cp /opt/source/identities3392-source-secours.service /etc/systemd/system/
python3 - <<'PY'
import hashlib,json,os,pathlib,subprocess,time,base64
p=pathlib.Path('/usr/local/libexec/ameesh-p1-3392-source/source3392.py')
s=p.read_text(); machine=pathlib.Path('/etc/machine-id').read_text().strip(); h=pathlib.Path('/etc/postgresql/17/main/pg_hba.conf'); st=h.stat(); sha=hashlib.sha256(h.read_bytes()).hexdigest()
cluster=subprocess.check_output(['runuser','-u','postgres','--','psql','-h','/var/run/postgresql','-d','ameesh','-Atc','SELECT system_identifier FROM pg_control_system()'],text=True).strip()
# Replace only the named target constants, without embedding a real target identity.
import re
for key, value in (("MACHINE", machine), ("CLUSTER", cluster), ("HBA_SHA", sha)):
    s, count = re.subn(r"(?m)^" + key + r" = '[^']+'$", key + " = " + repr(value), s)
    if count != 1:
        raise RuntimeError("unexpected SOURCE R2 constant: " + key)
s = s.replace("'uid': 104, 'gid': 111", f"'uid': {st.st_uid}, 'gid': {st.st_gid}")
p.write_text(s)
now=int(time.time()); deadline=now+1080
v='SCRAM-SHA-256$4096:'+base64.b64encode(b's'*16).decode()+'$'+base64.b64encode(b'a'*32).decode()+':'+base64.b64encode(b'b'*32).decode()
role=json.loads(subprocess.check_output(['runuser','-u','postgres','--','psql','-h','/var/run/postgresql','-d','ameesh','-Atc',"SELECT to_jsonb(a)-'rolpassword' FROM pg_authid a WHERE rolname='postgres'"],text=True))
c={'operation':'identities3392_a16f_v1','initial_password':None,'hba':{'sha256':sha,'uid':st.st_uid,'gid':st.st_gid,'mode':0o640},'start':now,'deadline':deadline,'machine_id':machine,'cluster':cluster,'approval_verified':True,'two_final_reviews':True,'external_audit_reviewed':True,'source_and_ag3_reboot_tested':True,'decision_id':1,'approval_id':2,'role':role,'temporary_verifier':v,'log_paths':['/var/log/postgresql/test.log']}
r=pathlib.Path('/var/lib/ameesh-p1-3392-source'); (r/'config.json').write_text(json.dumps(c)); (r/'armed').write_text('armed\n'); os.chmod(r/'config.json',0o600); os.chmod(r/'armed',0o600)
import datetime
when=datetime.datetime.fromtimestamp(deadline,datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
t=pathlib.Path('/opt/source/identities3392-source-secours.timer.in').read_text().replace('@SIGNED_UTC_DEADLINE@',when)
pathlib.Path('/etc/systemd/system/identities3392-source-secours.timer').write_text(t)
print('machine',machine,'cluster',cluster,'hba',sha,'uid',st.st_uid,'gid',st.st_gid,'deadline',deadline)
PY
systemctl daemon-reload
systemctl enable identities3392-source-secours.service
systemctl enable --now identities3392-source-secours.timer
systemctl show identities3392-source-secours.timer -p NextElapseUSecRealtime
