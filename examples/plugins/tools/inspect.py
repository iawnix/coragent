"""One request on stdin, one response on stdout; diagnostics belong on stderr."""
import json
import sys

request = json.load(sys.stdin)
assert request['schema_version'] == 'coragent-plugin-tool-request/1'
print(json.dumps({'schema_version': 'coragent-plugin-tool-response/1', 'ok': True,
                  'result': {'message': 'Example process tool', 'session': request['context']['session_id']}}))
