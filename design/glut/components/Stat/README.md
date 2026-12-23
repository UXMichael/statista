Kennzahl: ein Wert mit Einheit, Beschriftung darüber und Einordnung darunter.

**Aufbau:** `.g-stat` mit `__label` (was, seit wann), `__value` (Zahl in `figure-xl`, Einheit in `<small>`), `__sub` (Spanne, Vergleich, Umrechnung). Mehrere in `.g-stats`. `--sm` für Nebenkennzahlen (`figure`).

**Signatur:** `--live` setzt den Glutpunkt (`brand`, `radius-sm`) vor die Beschriftung. Er markiert den einen Wert, um den es gerade geht, höchstens einmal je Panel.

**Der Nutzer liefert:** Zahlen deutsch formatiert (`201,54`, Tausenderpunkt), Einheit immer dabei, Zeitbezug in der Beschriftung.

**Nicht:** Verlaufsfarben oder farbige Zahlen; Delta nur als Farbe (immer ▲/▼ und Vorzeichen).
