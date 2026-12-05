"""Protocol starter: advertise unavailable until a real scheduler is connected."""
import json
import sys

request = json.load(sys.stdin)
assert request['schema_version'] == 'coragent-external-job/1'
response = {'schema_version': 'coragent-external-job/1'}
if request['action'] == 'probe':
    response.update(available=False, queue={'reason': 'Connect your scheduler client before enabling submissions'})
else:
    response['error'] = {'code': 'adapter_not_configured', 'message': 'No scheduler client is configured',
                         'retryable': False, 'action_outcome': 'not_submitted'}
print(json.dumps(response))
