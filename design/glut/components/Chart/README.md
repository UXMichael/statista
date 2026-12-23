Linien- und Balkendiagramme nach festen Regeln; die Farben sind auf Farbsehschwäche geprüft.

**Farben:** Reihen in fester Reihenfolge `chart-1` (Orange), `chart-2` (Petrol), `chart-3` (Ocker), `chart-4` (Violett). Die Farbe folgt der Reihe, nicht dem Rang: Ein Filter färbt nie um. Ab fünf Reihen „Sonstige“ bilden oder kleine Vielfache zeigen. Bei Punktwolken und Karten höchstens drei Reihen.

**Linien und Flächen:**
- Linien 2 px, Endpunkt mit Rand in `surface` und dem Namen am Ende.
- Fläche unter einer einzelnen Reihe: deren Farbe mit 10 % Deckkraft (`.wash`).
- Balken höchstens 24 px dick, das freie Ende mit `radius-sm` gerundet.

**Achsen:**
- Gitter `chart-grid`, Achse `chart-axis`, beide als Haarlinie.
- Bezugslinie (Mittelwert, jetzt, morgen) 1,5 px gestrichelt in `ink-muted`, mit Name und Wert.
- Nur eine y-Achse.

**Bedienung:** Tooltip (`.g-tooltip`, `shadow-pop`) mit Fadenkreuz bei Linien. Unter jedem Diagramm „Tabelle anzeigen“ mit allen Werten.

**Der Nutzer liefert:** Daten, Einheit, Titel und Quellenangabe im Panel-Fuß.

**Nicht:** zwei y-Achsen; Regenbogenfarben; Statusfarben als Reihen; eine Zahl an jedem Punkt.
