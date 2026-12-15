import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STAFF_STATE_PATH", "/tmp/staff_state.json")
from staff.ui import Handler as _Handler

class handler(_Handler):
    pass
