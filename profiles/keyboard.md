## Keyboard board notes (keyboard)

- `kai context` summarizes matrix switches (`SW*`) and diodes (`D*`) by count in the net list. Inspect non-matrix parts such as reset switches and protection diodes individually with `kai pins <run> SW40,D1`.
- Check one diode per key, polarity against the project's convention (e.g. cathode toward ROW), row and column GPIOs against firmware matrix mapping, intentional diode sharing for alternate layout switches, and ghosting prevention.
- Switch positions follow the key layout imposed by the plate and case. Under a provisional policy, improvements to the layout itself may also be proposed.
