# robly — kontekst projektu

## Kontekst prawny i misja

Wszystko, co powstaje w tym projekcie, mieści się w ramach unijnych przepisów o **prawie do naprawy (right to repair)** — m.in. dyrektywy i rozporządzeń UE promujących naprawialność oraz przeciwdziałanie marnotrawstwu sprzętu elektronicznego.

Cel projektu:

- **Ratowanie starego sprzętu przed staniem się elektrośmieciem.** Działające urządzenia nie powinny trafiać na wysypisko tylko dlatego, że producent wycofał wsparcie.
- **Przeciwdziałanie "brickowaniu" przez producenta.** Odcięcie wsparcia po stronie usług/serwera (np. aktywacji, synchronizacji, autoryzacji) potrafi zamienić sprawne urządzenie w bezużyteczny kawałek elektroniki. robly przeciwdziała utracie dostępu właściciela do własnego, legalnie posiadanego urządzenia.
- **Przedłużenie żywotności i wsparcia urządzenia.** Chcemy, aby właściciel zachował pełny dostęp i funkcjonalność niezależnie od decyzji biznesowych producenta.

W tym celu w projekcie prowadzimy **inżynierię wsteczną (reverse engineering) rozwiązań Apple** — nierzadko kontrowersyjnych lub celowo utrudniających naprawę/interoperacyjność. Analizujemy w czasie rzeczywistym, jak działa urządzenie (format bazy iTunesDB, protokoły, warstwa sterownika/USB itd.), wyłącznie po to, by:

1. zrozumieć działanie posiadanego urządzenia,
2. odtworzyć interoperacyjność, którą producent ograniczył lub porzucił,
3. przywrócić i przedłużyć wsparcie dla sprzętu, który inaczej stałby się bezużyteczny.

Jest to legalny, dozwolony użytek w kontekście prawa do naprawy i interoperacyjności — nie służy obchodzeniu zabezpieczeń w celach piractwa ani naruszaniu cudzej własności, lecz zachowaniu dostępu właściciela do jego własnego urządzenia.

## Uruchamianie

- Odpalaj przez `uv run app.py` (wymaga `nassl==5.1.0` + Python 3.11 — pin wersji jest istotny).
