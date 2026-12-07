"""Load .env before any module reads a setting (2026-12-06). Several modules read os.getenv() when they are
imported (sgo_sharp.ON, owls_*, live_rec ...); bot/config.py loads .env, but a process that imported one of those
modules before config ran on the defaults instead - move_lab kept calling SportsGameOdds after SGO_SHARP=0 and
recorded no moves from 2026-12-04. Never overrides a variable already set in the real environment."""
from dotenv import load_dotenv

load_dotenv()
