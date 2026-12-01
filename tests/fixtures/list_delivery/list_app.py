import json
import sys

items = json.loads(sys.argv[1])
print(json.dumps({"items": items, "retry": False}))
