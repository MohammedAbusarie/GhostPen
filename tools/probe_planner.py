import sys

sys.path.insert(0, "src")
from aesp.batch.planner import BatchPlanner, PlannerOptions
from aesp.core.models import Passage, ProviderCapabilities

p = Passage(id="pas_a", doc_id="doc", order=0, page=1, bbox=(0,0,1,1), text=" ".join(f"w{i}" for i in range(400)))
pl = BatchPlanner()
for cap in (500, 120):
    caps = ProviderCapabilities(max_words_per_request=cap, max_items_per_request=50)
    opts = PlannerOptions()
    print("cap", cap, "-> resolved", pl.resolve_caps(caps, None, opts))
    batches = pl.plan("job", [p], capabilities=caps, options=opts)
    for b in batches:
        print("   batch words", b.words, "items", [(i.id, i.words) for i in b.items])
    print("   warnings", getattr(pl, "last_warnings", None))
