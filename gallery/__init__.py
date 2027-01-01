"""Проста локална галерия със снимки, тагове и търсене."""

import os

# numpy's own threads go on turning after every product and take the processor from the models, so a
# search by meaning takes twice as long. This works only before numpy is first imported
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# The library of Hugging Face asks its server for news once a day, even when it only loads a model from
# the disk. It may go out only while a model is downloaded (ai.online). It reads this when it is imported
os.environ["HF_HUB_OFFLINE"] = "1"

# onnxruntime gives the computer a number and tells Microsoft which models it runs. It reads this when it starts
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

__version__ = "0.3.0"  # the same as in pyproject.toml
