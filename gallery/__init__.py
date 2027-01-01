"""Проста локална галерия със снимки, тагове и търсене."""

import os

# numpy's own threads go on turning after every product and take the processor from the models, so a
# search by meaning takes twice as long. This works only before numpy is first imported
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

__version__ = "0.3.0"  # the same as in pyproject.toml
