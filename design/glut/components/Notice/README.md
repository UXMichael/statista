Hinweis im Seitenfluss: Information, Warnung, Fehler oder Erfolg, immer mit Symbol und fetter erster Zeile.

**Varianten:** `--info` (`petrol-tint`), `--warn` (`warning-tint`), `--danger` (`danger-tint`), `--ok` (`success-tint`). Fläche getönt, Text in `ink`, nur das Symbol farbig.

**Der Nutzer liefert:** ein 20-px-Symbol (SVG mit `currentColor`, Strichstärke 1.5), eine Titelzeile in `<strong>` (was ist passiert) und einen Satz (was jetzt zu tun ist). `role="alert"` nur für Fehler, sonst `role="status"`.

**Nicht:** farbiger Randstreifen links; Entschuldigungen („Leider…“); vage Fehler („Etwas ist schiefgelaufen“).
