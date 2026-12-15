"""Extract the 10 case-study message bodies (the plagiarism reference) into vera/data/case_bodies.json."""
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
text = open(os.path.join(ROOT, "examples", "case-studies.md"), encoding="utf-8").read()
bodies = []
for m in re.finditer(r"\*\*Composed message\*\*[^\n]*\n```\n(.*?)\n```", text, re.S):
    bodies.append(re.sub(r"\s+", " ", m.group(1)).strip())
os.makedirs(os.path.join(ROOT, "vera", "data"), exist_ok=True)
json.dump(bodies, open(os.path.join(ROOT, "vera", "data", "case_bodies.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(len(bodies), "case bodies written")
