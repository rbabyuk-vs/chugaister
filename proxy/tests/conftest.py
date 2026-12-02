import os
import sys
from pathlib import Path

os.environ.setdefault("GCP_PROJECT_ID", "test-project")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
