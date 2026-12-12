"""restic password command: print the password `bitrot backup prime` cached.

Run as a script (python3 .../bitrot/keyring_password.py [local|remote]) so it
works no matter which interpreter or PYTHONPATH restic's environment has.
Same as `bitrot backup password`.
"""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[1])
    from bitrot.backup import main
    sys.exit(main(["password", *sys.argv[1:]]) or 0)
