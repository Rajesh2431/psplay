import signal
import sys

from psplay.cli import main

# behave like a normal CLI when piped into head/less
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
sys.exit(main())
