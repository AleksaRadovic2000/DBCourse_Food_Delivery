# Food delivery — Design

## 1. Story

Kupac pregleda meni i naručuje više jela iz jednog restorana. Kuhinja vidi otvorene narudžbine od najstarije i menja njihov status redom. Kurir vidi svoje aktivne dodele. Potvrđena narudžbina ima sve stavke sa cenama koje su važile pri kupovini. Svaki prelaz statusa ima jedan zapis istorije, a ista narudžbina ima najviše jednog kurira.

## 2. Entities and relationships

### 2.1 Diagram

```mermaid
erDiagram
    RESTAURANT ||--o{ MENU_ITEM : offers
    RESTAURANT ||--o{ ORDER_HEADER : receives
    CUSTOMER ||--o{ ORDER_HEADER : places
    COURIER o|--o{ ORDER_HEADER : delivers
    ORDER_HEADER ||--|{ ORDER_LINE : contains
    ORDER_HEADER ||--|{ STATUS_CHANGE : records
    MENU_ITEM ||--o{ ORDER_LINE : supplies
```

### 2.2 Entity table

| Entitet | Značenje | Glavni atributi | Rast, ilustracija | Napomena |
| --- | --- | --- | --- | --- |
| Restaurant | Objekat koji prima narudžbine | ID, naziv | 1.000, +10 mesečno | Jedan vlasnik reda kuhinje |
| MenuItem | Jedna ponuda restorana | ID restorana i artikla, naziv, cena, aktivnost | oko 20.000, +200 mesečno | Cena je ceo broj u parama |
| Customer | Nalog kupca | ID, ime | 100.000, +1.000 mesečno | Niz njegovih narudžbina raste odvojeno |
| Courier | Dostavljač | ID, ime | 2.000, +50 mesečno | Može imati više aktivnih narudžbina |
| Order | Trenutno stanje kupovine | ID, kupac, restoran, status, verzija, kurir, vreme, ukupan iznos | +20.000 dnevno | Na početku nema kurira |
| OrderLine | Jedna stavka narudžbine | ID narudžbine, broj stavke, ID artikla, kopija naziva i cene, količina | oko +40.000 dnevno | Kopija se čuva i posle promene menija |
| StatusChange | Događaj jednog koraka | ID narudžbine, redni broj koraka, status, vreme, verzija | do +80.000 dnevno | Najviše četiri događaja po narudžbini |

## 3. Access patterns

| # | Obrazac | Šta pozivalac zna | Čitanje/pisanje | Rezultat | Pravilo | Vrh/s |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Restoran i meni | ID restorana | R | Zaglavlje i oko 20 stavki | — | 6 |
| 2 | Kreiranje narudžbine | Svoj ID, ID restorana, ID narudžbine i artikli s količinama | W | Jedno zaglavlje | Sve ili ništa, validan meni, ponovljiv zahtev | 4 |
| 3 | Nedavne narudžbine kupca | ID kupca, opcioni kursor | R | Do 20, najnovije prve | — | 4 |
| 4 | Promena statusa | ID narudžbine, viđena verzija, ciljni status | W | Jedan događaj | Dozvoljen sledeći korak, potrebna dodela za polazak | 4 |
| 5 | Detalji narudžbine | ID narudžbine | R | Zaglavlje, 1–20 stavki, 1–4 događaja | Jedan konzistentan snimak | 4 |
| 6 | Red kuhinje | ID restorana, opcioni kursor | R | Do 20, najstarije prve | Posle stabilizacije reda prisutne su samo otvorene | 12 |
| 7 | Dodela kurira i njegova lista | Za upis ID narudžbine i kurira, za čitanje ID kurira i opcioni kursor | W/R | Jedna potvrda ili do 20 dodela | Dodela najviše jednog kurira u statusu `preparing`. Spisak je samo za aktivne dodele. | 6 ukupno |

### 3.1 The hardest pattern

Obrasci 4 i 6 zajedno. Svaka promena prolazi kroz konkurentni upis nad istom narudžbinom, dodaje događaj i utiče na prikaz kuhinji. C1 testira završetak narudžbine jer isti upis uklanja članstvo i iz kuhinjskog i iz kurirskog reda.

## 4. DynamoDB design

### 4.1 Table choice

Jedna tabela. Meni deli PK sa restoranom, a stavke i istorija dele PK s narudžbinom. Drugačije pristupe služe tri retka globalna indeksa.

### 4.2 Entity chart

`t` je UTC vreme fiksne širine, `o` je ID narudžbine, a `n` redni broj sa vodećom nulom.

| Entitet | PK | SK | GSI1PK | GSI1SK | GSI2PK | GSI2SK | GSI3PK | GSI3SK |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Restaurant | `REST#r` | `META` | | | | | | |
| MenuItem | `REST#r` | `MENU#m` | | | | | | |
| Customer | `CUSTOMER#c` | `META` | | | | | | |
| Courier | `COURIER#k` | `META` | | | | | | |
| Order | `ORDER#o` | `META` | `CUSTOMER#c` | `t#o` | `REST#r` ako otvorena | `t#o` | `COURIER#k` ako dodeljena i otvorena | `t#o` |
| OrderLine | `ORDER#o` | `ITEM#nn` | | | | | | |
| StatusChange | `ORDER#o` | `STATUS#nn` | | | | | | |

### 4.3 Indexes

| Indeks | Ključevi | INCLUDE van ključeva | Retki | Obrazac | Cena i vidljivost |
| --- | --- | --- | --- | --- | --- |
| GSI1 | GSI1PK, GSI1SK | ID narudžbine, restoran, vreme, status, ukupno | Samo zaglavlja | 3 | Upis pri kreiranju i promeni projektovanog statusa. Eventualna konzistentnost. |
| GSI2 | GSI2PK, GSI2SK | ID narudžbine, vreme, status, ukupno | Samo otvorene | 6 | Upis pri kreiranju i promeni statusa, brisanje pri isporuci. Eventualna konzistentnost. |
| GSI3 | GSI3PK, GSI3SK | ID narudžbine, restoran, vreme, status | Samo aktivne dodele | 7b | Upis pri dodeli i prelasku na put, brisanje pri isporuci. Eventualna konzistentnost. |

### 4.4 Pattern to operation

| # | Operacija | Ključ | Uslov i transakcija |
| --- | --- | --- | --- |
| 1 | Strong `Query` | `PK=REST#r` | Jedna kolekcija, aplikacija razdvaja `META` i `MENU#` |
| 2 | Strong `GetItem` pa `TransactWriteItems` | `ORDER#o`, `CUSTOMER#c`, `REST#r` sa `META` ili `MENU#m` | Provera kupca, restorana, cene, naziva i aktivnog menija. `Put` zaglavlja, stavki i prvog događaja uslovljen odsustvom ključa. Isti ID i isti sadržaj vraćaju postojeće zaglavlje. |
| 3 | `Query GSI1` opadajuće | `GSI1PK=CUSTOMER#c` | Ograničenje i `LastEvaluatedKey` |
| 4 | Strong `GetItem` pa `TransactWriteItems` | `ORDER#o`, `META` i `STATUS#nn` | `Update` čuva uslov nad verzijom i statusom. Uslovni `Put` istorije. Za `delivered` isti `Update` uklanja četiri indeksna atributa GSI2 i GSI3. |
| 5 | Strong `GetItem` pa `TransactGetItems` | `ORDER#o` sa `META`, brojanim stavkama i četiri moguća koraka | Prvo čitanje otkriva nepromenljiv broj stavki. Drugo vraća konzistentan snimak zaglavlja, stavki i prisutnih događaja. |
| 6 | `Query GSI2` rastuće | `GSI2PK=REST#r` | Ograničenje i kursor. Članstvo određuju atributi indeksa. |
| 7 | `TransactWriteItems` i `Query GSI3` | `ORDER#o`, `COURIER#k` i `GSI3PK=COURIER#k` | Provera kurira i uslov `version`, `preparing` i prazan kurir. Zaglavlje dobija dodelu i oba indeksna ključa. |

### 4.5 Limits check

- [x] Najveća projektovana stavka je zaglavlje manje od 2 KiB uz pretpostavljene dužine. Limit stavke je 400 KiB.
- [x] Najveće kreiranje ima `2 + 2 + 2×20 = 44` akcije, ispod limita 100. Detalji traže najviše 25 ključeva.
- [x] Procena za jednu kuhinju u najprometnijem slučaju je 4,8 projektovanih promena/s i 8,4 čitanja/s na 1×. Aritmetika je u §6.
- [x] Pozivalac zna poslovne identifikatore. Broj stavki iz prvog čitanja izvodi interne ključeve detalja.

## 5. YDB design

### 5.1 Tables

Identifikatori, nazivi, statusi, hash i UTC vreme su `Utf8`, numerički atributi `Uint64`, a `active` je `Bool`. U tabelama su kolone obavezne. Prazan `courier_id` u zaglavlju označava odsustvo dodele.

| Tabela | Kolone | PK redom | Zašto |
| --- | --- | --- | --- |
| restaurants | restaurant_id, restaurant_name | restaurant_id | Tačan restoran |
| menu | restaurant_id, item_id, item_name, price, active | restaurant_id, item_id | Jedan prefiks za meni |
| customers | customer_id, customer_name | customer_id | Provera kupca |
| couriers | courier_id, courier_name | courier_id | Provera kurira |
| orders | order_id, customer_id, restaurant_id, created_at, order_status, version, courier_id, item_count, total, request_hash | order_id | Gleda se i menja po ID-u, u produkciji nasumičnom |
| lines | order_id, line_no, item_id, item_name, price, quantity | order_id, line_no | Raspon numerisanih stavki |
| history | order_id, step, order_status, version, changed_at | order_id, step | Raspon događaja po koracima |
| kitchen | restaurant_id, created_at, order_id, order_status, total | restaurant_id, created_at, order_id | Jedan vremenski sortiran raspon kuhinje |
| active | courier_id, created_at, order_id, restaurant_id, order_status | courier_id, created_at, order_id | Jedan raspon dodela kurira |

### 5.2 Indexes

| Indeks | Vrsta | Kolone | Obrazac | Cena i vidljivost |
| --- | --- | --- | --- | --- |
| orders.idx_customer | GLOBAL SYNC, covering | `(customer_id, created_at, order_id) COVER (restaurant_id, order_status, total)` | 3 | Kreiranje i promene statusa održavaju indeks u istoj transakciji. Lista koristi njegove kolone i vidi potvrđene promene. |

`kitchen` i `active` su obične kratke tabele sa eksplicitnim održavanjem članstva u transakciji. Njihovi ključevi omogućavaju direktne upite nad aktivnim skupom.

### 5.3 Pattern to query

| # | Upit | Pristup | Transakcija |
| --- | --- | --- | --- |
| 1 | Restoran po ID-u i meni `WHERE restaurant_id=$r ORDER BY item_id` | Tačan ključ + prefiks | Zajednički read-only snapshot |
| 2 | Pročitaj kupca, restoran i tražene artikle. `INSERT` u orders, lines, history, kitchen | Tačni ključevi i stavke iz jednog menija | Serializable, četiri tabele i sinhroni indeks na upisu |
| 3 | `orders VIEW idx_customer WHERE customer_id=$c ORDER BY created_at DESC, order_id DESC LIMIT ...` | Pokriven raspon | Jedan upit |
| 4 | Pročitaj zaglavlje, proveri verziju, ažuriraj orders, upiši history i ažuriraj ili obriši aktivne redove | Tačni ključevi | Serializable, do četiri tabele i indeks |
| 5 | Zaglavlje po ID-u, lines i history po prefiksu `order_id` | Jedan ključ i dva raspona | Zajednički read-only snapshot |
| 6 | `kitchen WHERE restaurant_id=$r ORDER BY created_at, order_id LIMIT ...` | Raspon primarnog ključa | Jedan upit |
| 7 | Proveri kurira, upiši orders i active. Za listu `active WHERE courier_id=$k ORDER BY created_at, order_id LIMIT ...` | Tačni ključevi pri upisu, jedan raspon pri čitanju | Serializable za dodelu |

### 5.4 Limits check

- [x] Ključ vode ID restorana, kupca, kurira ili narudžbine. Vreme je tek naredna kolona tamo gde je potrebno sortiranje.
- [x] Procenjeni red je do 2 KiB, ključevi redova kuhinje i kurira do oko 170 B sa kratkim ID-jevima. Oboje je unutar kursnih smernica.
- [x] Kreiranje piše u četiri tabele i u sinhroni indeks. Čita još tri tabele. U raspoređenom klasteru očekuje se više shardova. Tačan broj zavisi od fizičke raspodele relevantnih ključeva.

## 6. Hot-spot note

- **Lokacija.** `GSI2PK=REST#r00` u DynamoDB i prefiks istog restorana u `kitchen` u YDB. Status i dodela jedne konkretne narudžbine su zasebna tačka konkurencije.
- **Aritmetika.** Sa 70% od 12 čitanja/s dobija se 8,4 čitanja/s na 1×, odnosno 67,2/s na 8×. Uz procenu 20 × 300 B po punoj strani, za eventualna čitanja sa dve grupe od 4 KiB procena je 1 RCU po punoj strani, odnosno oko 67 RCU/s na 8×. Sa 20% od 4 kreiranja/s i četiri promene trajanja članstva po narudžbini (umetanje, dve izmene, brisanje), dobija se `4 × 0,20 × 4 = 3,2` indeksna upisa/s. Ako u kratkom vrhu taj restoran primi 30% kreiranja, procena raste na 4,8/s. Ovo je prosečna procena na stabilnom protoku.
- **DynamoDB.** Retki GSI i mala projekcija smanjuju rad po stranici. Pri stvarnom zasićenju može se uvesti sufiks iz hash-a narudžbine, uporedo čitati po rasponima i spojiti najstarije redove. Trošak raste sa brojem raspona i kursor postaje složeniji.
- **YDB.** Uski redovi kuhinje se čitaju po prefiksu. Praćenje shardova i SDK konflikata treba da pokaže da li je usko grlo isto ili dolazi od više upisa po statusu. Podela jednog restorana na podključeve traži spajanje sortiranih rezultata.

## 7. Assumptions and open questions

| Pretpostavka ili pitanje | Vrednost | Odeljci |
| --- | --- | --- |
| Obim i rast | Ilustrativne količine i stope iz §2.2. Četiri kreiranja/s je pretpostavljen vrh, 20.000/dan projektna ilustracija. | 2, 3 |
| Radna raspodela | 40 zahteva/s na 1×, redom 6/4/4/4/4/12/6. Oko pola #7 su dodele. | 3, 6, A1 |
| Veličina | 1–20 različitih stavki, količine 1–99, očekivano oko 20 artikala u meniju. Strana standardno 20, dozvoljeno do 100. | 3–6 |
| Identifikatori, vreme i cena | ID do 64 ASCII znaka, u primeni nasumični ID narudžbine. UTC sa šest cifara razlomka sekunde. Naziv do 120 UTF-8 bajtova i iznosi menija do 100.000 para su pretpostavke veličine podataka. | 4–6 |
| Definicija otvorene | `placed`, `preparing`, `on_the_way`. Dodela jednom u `preparing`, bez zamene kurira. | 3–5 |
| Verzija | Start 0, +1 pri svakoj promeni statusa i dodeli. Istorija pamti statuse, pa su verzije događaja 0, 1, 3, 4. | 4–5 |
| Topao ključ | 70% kuhinjskih čitanja forsirano prema r00, 20% narudžbina poslovna procena za njegov udeo, 30% kratki vrh za gornju procenu. Oko 300 B projektovanog elementa. | 6, A1 |
| Vidljivost i odluka | Tolerancija kuhinje u testu do 5 s da se GSI stabilizuje. Ako poslovni zahtev postane trenutna vidljivost posle potvrde na svakom čitanju, potrebno je promeniti DynamoDB put čitanja. | 4, 6, A3 |
| Granice projekta | Plaćanje, otkazivanje, zamena kurira, autorizacija i uređivanje menija kao korisnički obrasci nisu deo scenarija. | 1–3 |
