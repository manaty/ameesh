# SPDX-License-Identifier: AGPL-3.0-only
"""Project-scoped action policies compiled from trusted module selections.

The reserved rule is compiled by the core, never supplied by a descriptor.
It shares the existing applied module-policy store and has no lifecycle types.
"""
from __future__ import annotations

RULE = 'ameesh.action-classes'
# Existing development connector predates project-scoped module actions.
# Its default classification and always-active tooling policy remain compatible.
LEGACY = frozenset(('git-merge',))


UNSUPPORTED = 'project-action-unsupported'


def supports_operation(schemas, connector, operation):
    # Pre-schema connectors intentionally take free-form operations. Once
    # a connector declares an inventory, never fall back to untyped execution.
    return connector not in schemas or operation in schemas[connector]


def compile_policy(name, module, descriptor, classes, *, unsupported=None, shared=False):
    """Compile the local subset. Only canon sync stores the full, validated
    policy, since the same database also serves hosts with newer modules.
    """
    from .actions import ACTION_CLASSES, _IDENT_RE
    from .modules import NAME
    from .action_schemas import declared
    if any(rule.get('kind') == RULE for rule in descriptor['rules']):
        raise ValueError('module %s: action classes must come from the canon' % name)
    if not isinstance(classes, dict):
        raise ValueError('module %s: action_classes must be a mapping' % name)
    connectors = getattr(module, 'ACTION_CONNECTORS', {})
    schemas = declared(name, module)
    local = {}
    for connector, operations in classes.items():
        if (not isinstance(connector, str) or not NAME.fullmatch(connector)
                or not isinstance(operations, dict)):
            raise ValueError('module %s: invalid action_classes connector %r' % (name, connector))
        for operation, action_class in operations.items():
            if (not isinstance(operation, str) or not _IDENT_RE.fullmatch(operation)
                    or not isinstance(action_class, str) or action_class not in ACTION_CLASSES):
                raise ValueError('module %s: invalid action class for %s/%s'
                                 % (name, connector, operation))
            if connector not in connectors or not supports_operation(schemas, connector, operation):
                if unsupported is not None:
                    unsupported.append((connector, operation))
                continue
            local.setdefault(connector, {})[operation] = action_class
    selected = classes if shared else local
    if not selected:
        return descriptor
    return dict(descriptor, rules=[*descriptor['rules'],
                                  dict(kind=RULE, types=[], connectors=selected)])


def _provider_of(connector, *, require_installed=True, providers=None):
    """Provider serving a module connector name; None for core and legacy APIs.

    An installed provider that differs from the wrapper's is always refused:
    the action would be read from another module's connector. With
    `require_installed=False` (reconciliation), a name no longer served by any
    module is accepted: the outcome already happened and reading it must stay
    possible after the module is uninstalled.
    """
    from . import actions, connectors
    from .modules import registry
    if connector.name in connectors.CORE_NAMES:
        return None
    served = registry.action_connectors(providers=providers)
    entry = served.get(connector.name)
    if entry is None:
        if require_installed and isinstance(connector, connectors.ModuleConnector):
            raise actions.ActionError(actions.CONNECTOR, 'module connector is no longer installed')
        return None  # Existing direct-connector API, no module implementation.
    provider, _factory = entry
    if isinstance(connector, connectors.ModuleConnector) and provider != connector.provider:
        raise actions.ActionError(actions.CONNECTOR, 'module connector provider changed')
    return provider


def policy_class(db, connector, project, operation):
    """Return a module operation's applied class; unregistered legacy APIs keep defaults."""
    from . import action_schemas, actions, connectors
    from .modules import registry
    if connector.name in connectors.CORE_NAMES:
        return None
    providers = registry._discover()[0]
    provider = _provider_of(connector, providers=providers)
    if provider is None:
        # Approval only has a name, and a direct connector normally uses
        # defaults. Neither may stand in for an absent module operation.
        from .modules.storage import ModuleStore
        if ModuleStore(db).names_action(project, connector.name, operation):
            raise actions.ActionError(actions.CONNECTOR, 'module connector is not installed')
        return None
    schemas = action_schemas.declared(provider, providers[provider])
    if not supports_operation(schemas, connector.name, operation):
        raise actions.ActionError(actions.CONNECTOR,
                                  '%s/%s not supported by installed module version'
                                  % (connector.name, operation))
    policy = registry.action_policy(db, project, provider)
    if policy is None and connector.name in LEGACY:
        return None
    if policy is None:
        raise actions.ActionError(actions.CONNECTOR,
                                  'module %s is not active for project %s' % (provider, project))
    classes = [rule['connectors'].get(connector.name, {}).get(operation)
               for rule in policy['rules'] if rule.get('kind') == RULE]
    if len(classes) != 1 or classes[0] not in actions.ACTION_CLASSES:
        raise actions.ActionError(actions.CLASS, 'no canon class for module operation %s/%s'
                                  % (connector.name, operation))
    return classes[0]


def check_action(db, action, connector=None):
    """Recheck activation and class before approval and launch."""
    from . import actions
    from types import SimpleNamespace
    chosen = policy_class(db, connector or SimpleNamespace(name=action['connector']),
                          action['project'], action['operation'])
    if chosen is not None and chosen != action['class']:
        raise actions.ActionError(actions.CLASS, 'module operation class changed; propose a new action')


def check_reconcile(action, connector=None):
    """Recheck only the provider before a read-only reconciliation.

    Reconciliation observes an outcome that already happened: withdrawing the
    project policy, changing the operation's class or uninstalling the module
    must not leave an `unknown` action forever. Approval and launch keep the
    full activation check (`check_action`); a connector name now served by
    another provider is still refused.
    """
    from types import SimpleNamespace
    _provider_of(connector or SimpleNamespace(name=action['connector']),
                 require_installed=False)
