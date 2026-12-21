import os
import tempfile

# Use a throwaway database and never start background jobs or call paid APIs in tests.
_tmp = tempfile.mkdtemp(prefix="ng-test-")
os.environ["NG_DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["NG_SCHEDULER"] = "0"
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["ODDS_API_KEY"] = ""
