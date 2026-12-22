Glut ist das Design System für Anwendungen rund um Daten: amtliche Statistik, Energie- und Marktpreise, Importe und Auswertungen. Es soll ruhig, genau und vertrauenswürdig wirken. Orange ist das Signal und kommt sparsam zum Einsatz, Zahlen stehen im Vordergrund.

## Grundsätze

- **Die Zahl ist der Inhalt.** Flächen bleiben neutral (`surface`, `surface-page`). Orange (`brand`) markiert genau eine Stelle je Ansicht: den aktuellen Wert, die Hauptaktion oder die erste Datenreihe.
- **Quelle und Stand gehören dazu.** Jede Zahl hat eine Quellenangabe und einen Stand der Daten, sichtbar im Panel-Fuß (`caption`, `ink-muted`).
- **Ehrlich über Aktualität.** Live heißt „so aktuell, wie die Quelle es hergibt“. Verzug und Veröffentlichungszeit stehen dabei.
- **Ruhig statt laut.** Keine Verläufe, keine Schatten auf Panels, keine Dekoration. Haarlinien in `line` trennen.

## Sprache und Texte

- **Deutsch, ohne Anrede, sachlich.** Bedienelemente im Infinitiv („Import starten“, „Tabelle anzeigen“), Titel als Substantiv („Strommix Deutschland“).
- **Satzanfang groß, sonst normale Rechtschreibung.** Keine Großbuchstaben-Labels, keine Emojis.
- **Fehler sagen, was passiert ist und was zu tun ist:** „Abruflimit des Schlüssels erreicht. Eigenen Schlüssel als EIA_API_KEY eintragen.“ Keine Entschuldigungen.
- **Zahlen deutsch formatiert:** `201,54`, `264.614`, `−0,17 %` (echtes Minus), Datum `22.12.2026`, Uhrzeit `14:45 Uhr`. Einheit immer dabei, im Tabellenkopf statt in jeder Zelle.
- **Fachwörter so, wie die Quelle sie nennt:** Day-Ahead, Gebotszone, Referenzkurs, Spotpreis.

## Farbe

- **Flächen:** `surface-page` für die Seite, `surface` für Panels, Tabellen und Felder, `surface-sunken` für Tabellenköpfe, Code und Hover.
- **Text:** `ink` für Text und Zahlen, `ink-muted` für Nebentext, Einheiten, Achsen und Quellen. Beide halten mindestens 4,5:1 auf allen drei Flächen, hell wie dunkel.
- **Glut-Orange:**
  - `brand` ist das Signal: Glutpunkt, aktive Navigation, Datenreihe 1, Fläche ab 24 px. Kein Fließtext.
  - `brand-strong` füllt Primär-Buttons, mit `on-brand` als Text darauf.
  - `brand-text` ist Orange als Schrift (Links, Sekundär-Buttons).
  - `brand-tint` ist die ruhige Fläche für Auswahl und Badges.
- **Petrol** (`petrol`, `petrol-tint`) ist die zweite Farbe für Info und sekundäre Hervorhebung. Orange und Petrol sind auch bei Farbsehschwäche gut zu unterscheiden.
- **Status:** `success`, `warning` und `danger`, jeweils mit `-tint` als Fläche. Sie stehen immer zusammen mit einem Wort oder Symbol und werden nie als Datenreihe verwendet.
- **Dunkles Thema:** eigene, geprüfte Werte. Orange wird heller, deshalb ist `on-brand` dort fast schwarz.

## Schrift

Alle drei Familien stehen unter der SIL Open Font License 1.1. Sie dürfen frei genutzt, eingebettet und weitergegeben werden, auch kommerziell. Geladen werden sie über Google Fonts (`@import` am Anfang von `components/bundle.css`). Wer sie selbst ausliefert, nimmt die variablen Schnitte von Google Fonts oder Fontsource und legt den Lizenztext (OFL.txt) bei.

- **Schibsted Grotesk** (`font-display`): Überschriften `display`, `title-1` bis `title-3` und die Wortmarke. Kräftig und eng, mit leicht negativem Buchstabenabstand ab 24 px.
- **Public Sans** (`font-text`): Fließtext (`body`, `body-sm`), Bedienelemente (`label`), Quellen (`caption`) und alle Zahlen (`figure-xl`, `figure`). Zahlen in Tabellen und Kennzahlen immer mit `font-variant-numeric: tabular-nums`.
- **JetBrains Mono** (`font-mono`): nur Codes wie `12411-0001`, `nrg_pc_204` und Befehle (`code`). Nicht für Zahlen und Beschriftungen.
- **Satz:** Zeilen höchstens 72 Zeichen, linksbündig, kein Blocksatz. Fließtext 16/26, Tabellen 14/21.

## Abstand, Raster, Form

- **Abstände** in 4er-Schritten: `space-1` (4) bis `space-8` (72). Panel-Innenabstand und Abstand zwischen Panels sind `space-5`, zwischen Abschnitten `space-6`.
- **Raster:** Panels in einem Raster mit Spalten ab 480 px. Breite Inhalte wie Zeitreihen und Tabellen laufen über die volle Zeile, Inhalte linksbündig.
- **Rundungen:** `radius-sm` für Badges und Tooltips, `radius-md` für Buttons, Felder und Hinweise, `radius-lg` für Panels. Kleine Elemente haben kleinere Rundungen.
- **Schatten:** nur `shadow-pop` für Schwebendes (Tooltip, Menü, Dialog). Panels liegen flach mit Rahmen in `line`.

## Zustände und Bewegung

- **Fokus:** 2 px Ring in `brand-strong` mit 2 px Abstand, auf allen Flächen mindestens 3:1. Nie entfernen.
- **Hover:** Flächen wechseln zu `surface-sunken` oder `brand-tint`, nichts bewegt sich.
- **Deaktiviert:** 45 % Deckkraft und `cursor: not-allowed`, dazu ein Text, warum.
- **Bewegung:** nur als Antwort auf eine Handlung, höchstens 120 ms. Unter `prefers-reduced-motion: reduce` aus. Live-Werte springen und zählen nicht hoch.

## Diagramme

- **Reihen** in fester Reihenfolge `chart-1` bis `chart-4` (Orange, Petrol, Ocker, Violett), geprüft auf Farbsehschwäche in Hell und Dunkel. Die Farbe folgt der Reihe.
- **Achsen und Linien:** eine y-Achse, Gitter `chart-grid` und Achse `chart-axis` als Haarlinien, Linien 2 px, Namen am Linienende. Bezugslinien („jetzt“, Mittelwert) sind gestrichelt in `ink-muted`.
- **Zugänglichkeit:** Jedes Diagramm hat einen Tooltip und die Möglichkeit „Tabelle anzeigen“. Einzelheiten stehen in der Komponente Chart.

## Symbole und Marke

- **Kein Logo.** Die Anwendung wird mit ihrem Namen in `font-display` gesetzt, davor der Glutpunkt: ein Quadrat in `brand` mit `radius-sm`. Er ist das einzige Markenzeichen.
- **Symbole:**
  - Linien-Symbole 20 px mit Strichstärke 1,5 in `currentColor`, wie in der Komponente Notice: Info, Warnung, Fehler, Erfolg.
  - Pfeile ▲ ▼ nur für Veränderungen.
  - Weitere Symbole im selben Stil zeichnen (runde Enden, keine Füllungen); eine Symbolbibliothek gehört nicht zum System.
- **Keine Emojis**, auch nicht als Status.

## Komponenten

| Komponente | Wofür |
|---|---|
| Button | Aktionen; eine Primäraktion je Bereich |
| Field | beschriftete Eingabe und Auswahl mit Hinweis oder Fehler |
| Badge | Status als Wort mit Punkt |
| Notice | Info, Warnung, Fehler, Erfolg im Seitenfluss |
| Panel | Fläche für einen Inhaltsblock mit Quelle und Stand |
| Stat | Kennzahl mit Einheit und Einordnung, Glutpunkt für den aktuellen Wert |
| DataTable | Werte, Läufe, Kataloge; Zahlenspalten rechtsbündig |
| NavBar | obere Navigation mit Wortmarke |
| Chart | Linien und Balken nach festen Regeln |

Die Klassen stehen in `components/bundle.css` und beginnen mit `g-`. Für die richtige Schrift muss die Wurzel des Inhalts die Klasse `g-root` tragen. Das Dunkel-Thema schaltet `data-theme="dark"` am `<html>` ein.
