"""Connection settings and shared constants. Everything else imports from here."""
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RESULTS_DIR = ROOT / "results"

# --- connections (match docker-compose.yml) ---
PG_DSN = "postgresql://library:library@localhost:5433/library"
MONGO_URI = "mongodb://localhost:27017"
MONGO_DB = "library"
REDIS_URL = "redis://localhost:6379/0"
NEO4J_URI = "bolt://localhost:7687"
NEO4J_AUTH = ("neo4j", "librarypass")
QDRANT_URL = "http://localhost:6333"
QDRANT_COLLECTION = "books"

# --- business constants (the loan rules) ---
REFERENCE_DATE = date(2026, 6, 1)   # fixed "today": ages (and test results) never change over time
MAX_ACTIVE_LOANS = 3         # a member may hold at most 3 books at once
FINE_LIMIT_EUR = 5.00        # fines ABOVE this block new loans (exactly 5.00 is still fine)
LOAN_DAYS = 21
# The constants above only SEED the first rule set. The decision reads the CURRENT rule set from
# PostgreSQL (table rule_sets), so a rule change is a new versioned row, not a code edit.
INITIAL_RULE_VERSION = "loan-rules-v1"
INITIAL_RULES = {"max_active_loans": MAX_ACTIVE_LOANS, "fine_limit_eur": FINE_LIMIT_EUR, "loan_days": LOAN_DAYS}
DECISION_TTL_SECONDS = 300   # how long a cached decision lives in Redis

# --- vectors ---
EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
EMBED_DIM = 384
