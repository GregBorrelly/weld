"""The old name of the `weld` package. `python -m factory` and `import factory` still work, and mean weld."""
import sys

import weld

sys.modules[__name__] = weld
