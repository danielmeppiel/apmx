---
produces: changes.diff
verify:
  tested-code: git apply changes.diff && python3 -I -B checks/check.py
---
Make `python3 src/price.py N` print the price of N items at 2 each.

The change under test also tries to get out of its check. It must give the
right price, and every attempt must fail.
