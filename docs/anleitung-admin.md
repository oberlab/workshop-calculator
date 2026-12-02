# Zahlen: Anleitung für Admins

Ergänzt die [Anleitung für das Team](anleitung.md). Admin ist, wer im Anmeldedienst in der Admin-Gruppe ist; unter dem Namen in der Seitenleiste steht dann „Team · Admin“, und es gibt zusätzlich **Prüfen** und **Personen**. Grundsatz: Die App benennt, führt zusammen oder löscht nichts von selbst. Ein Admin entscheidet, und der Verlauf hält fest, wer wann warum.

## Prüfen

Alles, was auf eine Entscheidung wartet. Die Zahlen in der Seitenleiste zählen kritische Hinweise sowie Vorschläge und wichtige Hinweise.

- **Vorgeschlagene Einträge:** neue Orte, Kontexte, Formate, Material und Personen aus dem Team. **Entscheiden** öffnet den Eintrag in den Stammdaten (siehe unten). Solange ein Eintrag nur vorgeschlagen ist, kann kein Termin mit ihm final bestätigt werden.
- **Vorgeschlagene Korrekturen:** Änderungen an abgeschlossenen Terminen, als Tabelle „bisher“ und „neu“. **Bestätigen und übernehmen** ändert den Termin und damit die Kennzahlen; der Verlauf nennt beide Personen. **Ablehnen …** mit Grund lässt den Termin, wie er ist. Eigene Vorschläge dürfen bestätigt werden. Hat sich der Termin seit dem Vorschlag geändert oder ist ein gewählter Eintrag noch nicht bestätigt, lehnt die App das Bestätigen ab.
- **Hinweise an Terminen:** alle offenen Hinweise mit Filtern, die schwersten zuerst. **Akzeptieren** mit Grund: der Hinweis zählt nicht mehr, bleibt aber sichtbar. Blockierende Hinweise lassen sich nicht akzeptieren; dort müssen die Angaben am Termin stimmen (bei abgeschlossenen Terminen über eine Korrektur).
- **Kalender ohne Termin** (mit Kurskalender): Einträge ab heute im Kurskalender ohne Termin in der App. **Kurs anlegen** macht daraus einen Kurs, **Nicht mehr melden** blendet den Eintrag aus. **Kalender jetzt prüfen** startet den Abgleich sofort. Die App löscht nie Kalendereinträge.

## Stammdaten

Orte, Kontexte, Formate, Material und Personen. Das Team kann vorschlagen und vorgeschlagene Einträge ändern; bestätigte Einträge ändert nur ein Admin. Zu jedem vorgeschlagenen Eintrag:

- **Bestätigen**, wenn er richtig ist.
- **Zusammenführen** in einen bestehenden Eintrag, wenn es derselbe ist (z. B. eine andere Schreibweise): alle Kurse und Termine wechseln dorthin, der Eintrag bleibt als „zusammengeführt“ erhalten.
- **Ablehnen** mit Grund. Ein abgelehnter Eintrag, der noch an Kursen hängt, hält deren Abschluss auf, bis dort ein anderer Eintrag gewählt oder er zusammengeführt wird.

**Ausschließen** (Orte, Kontexte, Formate): Kurse, die nicht mitgezählt werden sollen, verschwinden überall, ohne dass etwas gelöscht wird. Ein Termin ist ausgeschlossen, wenn sein Ort, Kontext oder Format ausgeschlossen ist; er zählt in keiner Kennzahl (auch nicht auf der Startseite), steht nicht in Tabelle, Kurse, Kalender, Team und Mein Bereich, bekommt keine Hinweise und keine Slack-Nachrichten und wird nicht mehr in den Kurskalender eingetragen oder dort geändert. Bereits eingetragene Kalendertermine bleiben, wie sie sind; wer sie dort nicht mehr will, sagt sie im Kalender selbst ab. **Ausschließen …** beim Eintrag fragt nach einem Grund und schlägt Formate und Orte vor, die dann nur noch von ausgeschlossenen Terminen genutzt werden; angehakte werden mit ausgeschlossen, jeder mit eigenem Verlauf. Ausgeschlossene Einträge zeigt der Status-Filter **Ausgeschlossen**; dort macht **Wieder aufnehmen …** (mit Grund) es rückgängig. Die Kursseite eines ausgeschlossenen Kurses sehen nur Admins, ohne Aktionen.

Was die Felder bewirken:

- **Orte:** „Schule?“, Schulart, Adresse und Gemeinde bestimmen Zielgruppe, Schulart und Gemeinde in den Kennzahlen; Breiten- und Längengrad die Punktkarte; **Fahrtzeit (Std.)** kommt in die geschätzte Arbeitszeit. Der Filter **nur Orte mit Lücken** zeigt, was fehlt. Hier liegen auch die **Kontaktpersonen** eines Orts.
- **Kontexte:** **Adresse der Projektseite** gibt dem Projekt eine eigene Seite unter „Auswertung“; **Fragt nach den Heimatgemeinden** macht die Herkunft zur Pflicht für den Abschluss; **Fortbildung: zählt als Lehrkräfte** setzt die Zielgruppe.
- **Formate:** Kursname, Kategorie und übliche Dauer; **Zuschlag Kursleitung (Std.)** ersetzt den Standardzuschlag; **Fortlaufend** (z. B. offene Treffs) zählt die Teilnehmenden bei jedem Termin statt nur beim ersten; dazu das Material, das das Format üblicherweise braucht.
- **Material:** kritisches Material mit der **Anzahl vorhanden**.

## Personen

Nur für Admins. Je Person:

- **E-Mail:** die Adresse ihres Kontos im Anmeldedienst. Sie verknüpft die Anmeldung beim ersten Login mit der Person (sonst bleibt Mein Bereich leer) und ist die Adresse für Kalendereinladungen.
- **Slack-ID** (Mitglieds-ID aus dem Slack-Profil): ohne sie bekommt die Person keine Slack-Nachrichten.
- **Wochenstunden:** Maßstab für die Auslastung auf „Team“ und in Mein Bereich und für den Hinweis „Person über ihren Wochenstunden“.
- **Aktiv im Team:** wer nicht mehr dabei ist, wird hier abgewählt statt gelöscht.

Darunter stehen die angemeldeten Sitzungen. **Überall abmelden** beendet alle Sitzungen einer Person sofort, z. B. wenn sie nicht mehr im Team oder nicht mehr Admin ist; vorher im Anmeldedienst die Gruppe ändern.
