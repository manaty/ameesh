import pathlib, time, unittest
from tests import test_5162_controller_identities as t
original = t.tool.enroll
def wrapped(*args, **kwargs):
    value = original(*args, **kwargs)
    pathlib.Path('/opt/fixture-tmp/enroll-finished').write_text('enroll returned\n')
    time.sleep(120)
    return value
t.tool.enroll = wrapped
unittest.main(module=t, defaultTest='RealIdentityTest.test_real_identity_contract_idempotency_and_no_output_credentials', verbosity=2)
