"""The panel's privacy policy and terms take the operator's details from .env.

LEGAL_CONTACT, LEGAL_LOCATION and LEGAL_BACKUPS replace the "[Operator: ...]"
placeholders in webapp/legal.py; unset or blank, the placeholders stay.

Run: python tests/test_legal.py /path/to/Tausendsassa
"""
import os
import re
import sys
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

from webapp import legal

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


for key in legal.PLACEHOLDERS:
    os.environ.pop(key, None)

print("every placeholder in the text has a setting")
found = set(re.findall(r"\[Operator:[^\]]*\]", legal.PRIVACY_POLICY + legal.TERMS_OF_SERVICE))
check(found == set(legal.PLACEHOLDERS.values()), "placeholders in the text: %s" % sorted(found))

print("unset: the placeholders stay")
check(legal.privacy_policy() == legal.PRIVACY_POLICY, "privacy policy unchanged")
check(legal.terms_of_service() == legal.TERMS_OF_SERVICE, "terms unchanged")

print("set: the values replace them")
os.environ.update(
    LEGAL_CONTACT="Open an issue at [the tracker](https://example.com/issues)",
    LEGAL_LOCATION="the United States",
    LEGAL_BACKUPS="A copy of the database is made every night and kept for 14 days.",
)
privacy, terms = legal.privacy_policy(), legal.terms_of_service()
check("[Operator:" not in privacy + terms, "no placeholder left")
check("run on a server in the United States." in privacy, "location")
check("- Open an issue at [the tracker](https://example.com/issues)\n" in privacy, "contact in the privacy policy")
check("- Open an issue at [the tracker](https://example.com/issues)\n" in terms, "contact in the terms")
check("- **Backups**: A copy of the database is made every night and kept for 14 days.\n" in privacy,
      "backups")

print("HTML in a value shows as text")
os.environ["LEGAL_CONTACT"] = "<script>alert(1)</script>"
privacy = legal.privacy_policy()
check("<script>" not in privacy and "&lt;script&gt;" in privacy, "escaped")

print("a blank value counts as unset")
os.environ["LEGAL_LOCATION"] = "   "
check(legal.PLACEHOLDERS["LEGAL_LOCATION"] in legal.privacy_policy(), "location placeholder stays")

print(f"\nAll {ok_count} checks passed.")
