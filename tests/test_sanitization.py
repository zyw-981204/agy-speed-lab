import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".cache"}

# Generic privacy patterns (absolute personal home dirs, real emails, credential prefixes)
USER_HOME_RE = re.compile(r"(?:/Users/|/home/|C:\\\\Users\\\\)([A-Za-z0-9._-]+)[/\\\\]")
ALLOWED_PLACEHOLDER_USERS = frozenset({"u", "user", "example", "runner", "secret_user", "alice", "bob"})

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "localhost", "users.noreply.github.com"})

SECRET_PREFIX_RE = re.compile(
    r"(?:"
    r"\bghp_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
    r"\bsk-[A-Za-z0-9]{20,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|"
    r"\bAIza[0-9A-Za-z_-]{35}\b|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r")"
)


def _load_optional_denylist() -> list:
    path = os.environ.get("AGY_SPEED_LAB_DENYLIST_FILE", "").strip()
    if not path or not os.path.isfile(path):
        return []
    terms = []
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            s = line.strip()
            if s and not s.startswith("#"):
                terms.append(s.lower())
    return terms


class TestSanitization(unittest.TestCase):
    def test_zero_privacy_or_secret_leaks_across_repository(self):
        external_denylist = _load_optional_denylist()
        violations = []

        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fname in sorted(filenames):
                full_path = os.path.join(dirpath, fname)
                rel_path = os.path.relpath(full_path, REPO_ROOT)
                try:
                    with open(full_path, "rb") as fh:
                        raw = fh.read()
                except OSError:
                    continue
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="ignore")
                text_lower = text.lower()

                for idx, needle in enumerate(external_denylist):
                    if needle in text_lower:
                        violations.append(f"{rel_path}: matched external denylist index #{idx}")

                # Skip regex self-definitions inside this test file
                if rel_path == os.path.join("tests", "test_sanitization.py"):
                    continue

                for m in USER_HOME_RE.finditer(text):
                    uname = m.group(1).lower()
                    if uname not in ALLOWED_PLACEHOLDER_USERS:
                        violations.append(f"{rel_path}: hardcoded user home directory pattern")
                        break

                for m in EMAIL_RE.finditer(text):
                    domain = m.group(1).lower()
                    if domain not in ALLOWED_EMAIL_DOMAINS:
                        violations.append(f"{rel_path}: real email address pattern")
                        break

                if SECRET_PREFIX_RE.search(text):
                    violations.append(f"{rel_path}: credential/private-key token pattern")

        self.assertEqual(violations, [], "Sanitization violations found:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
