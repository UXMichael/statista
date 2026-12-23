Datentabelle für Werte, Läufe und Kataloge.

**Aufbau:** `<table class="g-table">` mit `<thead>` (Kopf auf `surface-sunken`, `ink-muted`). Zahlenspalten bekommen `class="num"` (rechtsbündig, Ziffern gleicher Breite). Codes in `<code>` (JetBrains Mono). Ausgewählte Zeile `aria-selected="true"` (`brand-tint`). Veränderungen mit `.g-delta-up` / `.g-delta-down` (Pfeil plus Vorzeichen, Textfarbe `ink`).

**Der Nutzer liefert:** die Zeilen; Einheit im Spaltenkopf, nicht in jeder Zelle; Datum als TT.MM.JJJJ.

**Nicht:** Zebrastreifen; Rot/Grün für Veränderungen (Richtung ist keine Bewertung); abgeschnittene Zahlen.
