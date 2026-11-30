# Food delivery — Test plan and local prototype

## Part A. The test plan

### A1. Workload and targets

| # | Operacija | Vrh zahteva/s | Raspodela ključeva | Udeo |
| --- | --- | --- | --- | --- |
| 1 | Meni | 6 | Uniformno po restoranima | 15% |
| 2 | Kreiranje | 4 | Uniformno po restoranima i kupcima, nasumičan testni izbor | 10% |
| 3 | Lista kupca | 4 | Uniformno po kupcima | 10% |
| 4 | Status | 4 | Narudžbine koje trenutno imaju izvodljiv sledeći korak. Ciljani konflikt zasebno u C1. | 10% |
| 5 | Detalji | 4 | Uniformno po 80 istorijskih narudžbina | 10% |
| 6 | Red kuhinje | 12 | Uniformno ili 70% namerno na r00, uz uniformni ostatak | 30% |
| 7 | Dodela i lista kurira | 6 | Približno pola dodela iz spremnog skupa, pola čitanja po uniformnom kuriru | 15% |
| | Ukupno | 40 | | 100% |

Ciljevi na 1× i 2× za oba profila su p95 ≤ 200 ms za red kuhinje, p99 ≤ 750 ms za kreiranje, tehničke greške < 1% i retry < 5% svih zahteva. Zasebno brojati poslovna odbijanja i zahteve bez pripremljene narudžbine za odgovarajući korak. Red kuhinje na DynamoDB treba da se stabilizuje u roku od 5 s pri proveri C5.

Invarijanta posle potvrde i stabilizacije čitanja je da svaka otvorena narudžbina ima tačno jedno članstvo u svom kuhinjskom redu. Aktivni red kurira sadrži tačno otvorene narudžbine dodeljene tom kuriru. Svaki korak statusa postoji jednom, a poslednji korak istorije odgovara zaglavlju. Stavke daju isti zbir kao zaglavlje i čuvaju originalne nazive i cene.

### A2. Data

| Entitet | Projektni obim | Lokalno | Raspodela i generator |
| --- | --- | --- | --- |
| Restorani i meni | 1.000, oko 20.000 stavki | 20, 400 stavki | `seed`, po 20 artikala, poslednji neaktivan |
| Kupci | 100.000 | 100 | `seed`, ravnomerno |
| Kuriri | 2.000 | 30 | `seed`, ravnomerno |
| Narudžbine, stavke i istorija | oko 20.000, 40.000 i do 80.000 novih/dan | 80 isporučenih, 160 stavki, 320 događaja pre testova | `history_seed`, 40 isporučenih za r00, ostatak za r01–r19 |
| Otvorene narudžbine | Zavisi od trajanja isporuke | 60 novih po profilu, uz narudžbine preostale od provera i ranijih koraka | `workload.prepare`, pola spremno za dodelu, pola tek kreirano |

Isti deterministički ID-jevi, sadržaj menija i istorijsko logičko vreme koriste se za obe baze. Vreme živih operacija, red niti i eventualni retry prirodno mogu da se razlikuju.

### A3. Consistency tests

| Test | Pravilo i referenca | Izvršavanje | Očekivanje | Proizvod |
| --- | --- | --- | --- | --- |
| C1 | Jedan prelaz i jedan događaj, dizajn 3.1, 4.4/4 i 5.3/4 | 30 niti zatvara istu dodeljenu narudžbinu sa verzijom 3 | Jedan upis, jedan događaj i 29 idempotentnih odgovora. Konačno stanje `delivered`. | Oba |
| C2 | Atomicitet, validan meni, snapshot cena, dozvoljeni koraci, dizajn 4.4/2,4 i 5.3/2,4 | Nevažeća stavka, promena menija ili konflikt prvog događaja tokom upisa, zatim pokušaj preskakanja statusa, pogrešna verzija i pokušaj polaska bez kurira | Bez novog parcijalnog reda. Nevažeće operacije odbijene. Stara stavka ima 500 para, nova verzija menija 900 para. | Oba |
| C3 | Samo jedan kurir, dizajn 4.4/7 i 5.3/7 | 30 različitih kurira učestvuje u trci istog trenutka u `preparing`. Potom se bira pobednik iz zaglavlja i narudžbina se dostavlja. | Jedna dodela i 29 odbijanja. Aktivni red sadrži samo pobedničku dodelu dok je otvorena. | Oba |
| C4 | Invarijanta posle A1, dizajn 4.3 i 5.2 | Posle C1–C3 prebroj redove u svim lokalnim redovima kuhinje i kurira i proveri detalje ustanovljenih narudžbina. | 82 isporučene sa kompletnim stavkama i istorijom, jedna otvorena, nula aktivnih dodela u tom trenutku. | Oba |
| C5 | Read-your-writes, redosled i paginacija, dizajn 4.3, 5.2 i 5.3 | 20 kreiranja, prvo čitanje kupca i kuhinje odmah, zatim dodela i čitanje kurira. Provera kursora sa stranicom od 7. | YDB bez prvih promašaja. DynamoDB beleži promašaje i eventualnu stabilizaciju do 5 s. Vraćeno svih 20 ključeva u oba očekivana redosleda. | Oba |
| C6 | Isti ID ne može promeniti sadržaj, dizajn 4.4/2 i 5.3/2 | 30 niti koristi isti ID narudžbine i 30 različitih količina. | Jedan pobednik, 29 odbijanja, jedna stavka i jedan početni događaj. | Oba |

### A4. Scalability

| Korak | Ponuđeno | Lokalna dužina | Očekivanje pre merenja |
| --- | --- | --- | --- |
| 1× | 40/s | 12 s | Niski repovi i propusnost blizu ponuđene |
| 2× | 80/s | 12 s | Isti ciljevi kao za 1× |
| 4× | 160/s | 12 s | Počinje da se vidi trošak više poziva po upisu |
| 8× | 320/s | 12 s | Najverovatnije mesto lokalnog kolena ako neki korak zasiti proces ili klijenta |

Izvesti pun niz za uniformni, zatim za neravnomeran profil. Sa uniformnim ostatkom očekuje se oko 71,5% kuhinjskih zahteva na r00 u neravnomernom profilu. Klijent koristi 32 radne niti, do 128 zakazanih i tekućih poziva, i beleži kada je lokalni red pun. Početak merenja je planirano vreme slanja, tako da čekanje na klijentu ulazi u latenciju. Koraci se izvršavaju uz rast broja narudžbina. Za produkcioni eksperiment predviđa se odvojeni višeminutni stabilan period po koraku i par opterećenih kontrolnih ključeva.

Očekivano lokalno koleno je između 4× i 8×, ako prateće sekvencijalne operacije i konkurencija radnika počnu da usporavaju throughput. Na 8× procenjenih 67,2 čitanja/s na vrućem ključu daleko je od ilustrativnog ograničenja fizičke DynamoDB particije, pa se lokalna razlika ispituje kao ponašanje implementacije i klijenta.

### A5. Failures

| Test | Gde i šta se podmeće | Uslov prolaza |
| --- | --- | --- |
| F1 | DynamoDB SDK poziv uspe, a omotač izgubi odgovor. YDB klijent gubi odgovor posle potvrđenog povratka iz upisa, pa poziva isti zahtev. | Isti ID, isti rezultat, dve stavke i jedan događaj. |
| F2 | DynamoDB dva injektovana `ThrottlingException`. YDB dva `Aborted` na ulazu u transakciju. | Tri pokušaja i dva retry, posle čega obrada nastavlja. Klijenti imaju ograničen retry budžet. |
| F3 | Restart pojedinačnog servisa iz zasebnog Docker Compose projekta sa trajnim volume-om. | Postojeći klijent ponovo čita u 30 s. Sve potvrđene narudžbine pre restarta postoje i novi upis radi. |
| F4 | Gubitak fizičkog YDB čvora u višečvornom klasteru, plan eksperimenta. | Meriti neuspešne upise, vreme oporavka i proveriti sve prethodno potvrđene ID-jeve. |

### A6. Signals and decision rule

| Signal | Izvor | Prag | Akcija |
| --- | --- | --- | --- |
| p50, p95, p99 i uspešna propusnost | `test_run.json`, raspored i vreme odgovora | Ciljevi A1 i usporavanje između stepenika | Uporedi obrazac 6 u oba profila i raspodelu per-pattern latencija |
| Greške i retry | Dnevnik klijenta po koraku | < 1% grešaka i < 5% retry pri 1× i 2× | Proveri zasićenje klijenta, servera i kategoriju greške |
| DynamoDB throttling | Izuzeci klijenta, na AWS-u CloudWatch | Nula pri 1× i 2× | Proveri kapacitet i najaktivnije ključeve |
| DynamoDB neuspešni uslovi i YDB abortovi | Razlozi otkazivanja, YDB SDK i broj pokušaja | C1/C3/C6 prema očekivanju, neočekivani konflikti u rampi < 5% | Proveri da li se isti ID nenamerno šalje kroz više tokova |
| Čitanja po restoranu i trošak upita | r00 u rampi, DynamoDB `ConsumedCapacity`, YDB `EXPLAIN`; cloud Contributor Insights ili YDB shard metrike za fizički raspored | Očekivana koncentracija 71,5%. P95 kuhinje preko 200 ms pri 2× samo u neravnomernom profilu pokreće analizu ključa. | Razmotri podelu samo ako se zasićenje potvrdi na tom ključu |

Promeni šemu kada se naruši invarijanta ili kuhinja pri 2× ne ispunjava cilj zbog dokazano toplog ključa. Promeni kapacitet ako oba profila jednako propadaju i metrički je potvrđeno opšte zasićenje. Prihvati dizajn za provereni obim ako funkcionalne provere i ciljevi na 1×/2× prolaze.

## Part B. Local prototype checklist

### B1. Environment

- [x] Docker Compose pokreće oba lokalna servisa. DynamoDB Local 3.3.2, YDB server 26.2.1.14, Python 3.12, boto3 1.44.6 i YDB SDK 3.35.0.
- [x] Lokalni krajevi su HTTP `127.0.0.1:18000` i gRPC `localhost:12136` sa bazom `/local`. Zato prototip može da radi dok su standardni kursni portovi zauzeti.

### B2. Tables and indexes

| Proizvod | Objekti | Kreiranje | Dizajn | Gotovo |
| --- | --- | --- | --- | --- |
| DynamoDB | Jedna tabela i GSI1, GSI2, GSI3 | `Dynamo.create` | 4.2–4.3 | ✓ |
| YDB | Devet tabela i `orders.idx_customer` | `YDB.create` | 5.1–5.2 | ✓ |

### B3. Seed data

- [x] Po bazi je inicijalno kreirano 1.110 logičkih redova ili elemenata, bez internih indeksa. Sastav je naveden u A2.
- [x] `verify.py` svaki put kreira i uklanja svoje tabele sa zasebnim prefiksom. Notebook omogućava korak po korak prikaz.

### B4. The seven patterns as functions

| # | Funkcija na oba adaptera | DynamoDB | YDB |
| --- | --- | --- | --- |
| 1 | `restaurant_menu` | ✓ | ✓ |
| 2 | `place_order` | ✓ | ✓ |
| 3 | `recent_orders` | ✓ | ✓ |
| 4 | `change_status` | ✓ | ✓ |
| 5 | `order_details` | ✓ | ✓ |
| 6 | `kitchen_queue` | ✓ | ✓ |
| 7 | `assign_courier` i `courier_orders` | ✓ | ✓ |

### B5. The race on the hard pattern

- [x] C1 koristi 30 istovremenih zahteva po bazi. Granice i očekivani ishod su u A3. Ostvareni brojevi pokušaja i provereni rezultat su u [obrascu rezultata](Food_Delivery_3_Results.md) i [sirovom izveštaju](test_run.json).
