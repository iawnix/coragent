"""Protocol starter: advertise unavailable until a real scheduler is connected."""
import json
import sys

request = json.load(sys.stdin)
assert request['schema_version'] == 'coragent-external-job/1'
response = {'schema_version': 'coragent-external-job/1'}
if request['action'] == 'probe':
    response.update(available=False, error='Connect your scheduler client before enabling submissions')
else:
    outcome = 'not_submitted' if request.get('action') == 'submit' else 'unknown'
    response['error'] = {'code': 'adapter_not_configured', 'message': 'No scheduler client is configured',
                         'retryable': False, 'action_outcome': outcome}
print(json.dumps(response))
