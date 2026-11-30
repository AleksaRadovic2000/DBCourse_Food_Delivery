# Food delivery — Results and optimization log

## 1. Peer review

Ocene u tabeli su tehnička samoprovera prema sedam stavki iz dizajna.

| # | Obrazac | DynamoDB | G/A/R | YDB | G/A/R |
| --- | --- | --- | --- | --- | --- |
| 1 | Restoran i meni | Jedan PK raspon | G | Zaglavlje i raspon menija u snapshotu | A |
| 2 | Kreiranje | Provere ključeva i uslovna transakcija | A | Više tabela i sinhroni indeks | A |
| 3 | Lista kupca | GSI1 raspon, eventualno čitanje | G | Pokrivajući indeksni raspon | G |
| 4 | Status | Uslov nad verzijom i transakcioni događaj | A | Višetabelna transakcija | A |
| 5 | Detalji | Otkrivanje broja stavki i transakcioni snapshot | A | Tri čitanja u snapshotu | A |
| 6 | Red kuhinje | GSI2 raspon, eventualno čitanje | G | PK raspon | G |
| 7 | Dodela i lista | Uslovna dodela, GSI3 čitanje | A | Transakcija za dodelu, PK raspon za listu | A |

| # | Pitanje za tehničku proveru | Provera dizajna §8 | Ishod |
| --- | --- | --- | --- |
| 1 | Šta se dešava kada više niti istovremeno uklanja istu narudžbinu iz oba reda? | 3 | C1 i C4 proveravaju jedan događaj i odsustvo članstva posle isporuke. |
| 2 | Šta se dešava kada isporučena narudžbina privremeno ostane u GSI2? | 6 | Upis proverava osnovno stanje. C5 meri prvo čitanje i stabilizaciju GSI-ja. |
| 3 | Šta se dešava kada kuhinja traži jedan restoran sa mnogo istorije? | 5, 6 | Upoređeni su kontrolni upit i dva predviđena pristupa u §4. |


## 2. Test run log

| Test | Očekivanje | DynamoDB Local | YDB Local | Signal i odluka |
| --- | --- | --- | --- | --- |
| C1 | Jedan `delivered`, 29 potvrda postojećeg događaja | 1 + 29, 12 retry | 1 + 29, 11 retry | Prolaz. Istorija ima jedan terminalni korak, a oba reda se prazne. |
| C2 | Nema parcijalnog upisa, nevažeći zahtevi odbijeni | 0 parcijalnih redova | 0 parcijalnih redova | Prolaz. Izazvana greška transakcije, provereni koraci i snapshot cene 500/900 para. |
| C3 | Jedan dodeljen kurir i 29 odbijanja | 1 + 29, 29 retry, k21 | 1 + 29, 21 retry, k29 | Prolaz. Isti kurir u zaglavlju i listi dok je narudžbina otvorena. |
| C4 | 82 isporučene, jedna otvorena, nula aktivnih dodela | 82 / 1 / 0 | 82 / 1 / 0 | Prolaz. Provereni zaglavlja, istorija, stavke i redovi. |
| C5 | 20 prvih čitanja po listi, 20 elemenata sa paginacijom, stabilizacija do 5 s | 0/0/0 prvih promašaja. Kupac i kuhinja zajedno najviše 17,7 ms. | 0/0/0 prvih promašaja. Kupac i kuhinja zajedno najviše 20,4 ms. | Prolaz. Redom su mereni kupac, kuhinja i kurir. To je lokalni uzorak eventualnog čitanja GSI-ja. |
| C6 | Pod istim ID-jem jedan sadržaj i 29 odbijanja | 1 + 29 | 1 + 29 | Prolaz. Jedna stavka i jedan početni događaj. |
| F1 | Jedan efekat posle izgubljenog odgovora | 1 zaglavlje, 2 stavke, 1 događaj | 1 zaglavlje, 2 stavke, 1 događaj | Prolaz. Ponovni zahtev vraća istu narudžbinu. |
| F2 | Tri pokušaja, od kojih dva retry | 3 / 2, `ThrottlingException` | 3 / 2, `Aborted` | Prolaz. Greške su injektovane u klijentu. |
| F3 | Sve potvrđene narudžbine sačuvane i oporavak u 30 s | 106 potvrđenih, 2,97 s | 106 potvrđenih, 4,71 s | Prolaz. Isti klijent se oporavio i novi upis je uspeo. |
| F4 | Gubitak čvora višestrukog YDB klastera | — | Plan za višečvorni klaster | Ostaje za drugo okruženje. |

Završno stanje u C4 odgovaralo je invarijanti. Za 82 isporučene provereni su zbir stavki, verzije istorije i poravnanje poslednjeg događaja sa zaglavljem. U tom koraku jedan otvoreni zapis pripada kuhinji i nijedan završen zapis nema aktivno članstvo. C5 i C6 su zatim kreirali svoje narudžbine. Sve izmerene vrednosti dostupne su u [test_run.json](test_run.json).

## 3. Ramp results

Latencije su u milisekundama i računaju se od planiranog vremena slanja do uspešnog odgovora. Svaki korak traje 12 s. Ponuđeni zahtevi kojima u tom trenutku nedostaje narudžbina spremna za njihov korak evidentirani su u `no_eligible_order` i ulaze u ponuđeni obim, odvojeno od tehničkih grešaka.

| Baza | Profil | Korak | Ponuđeno/s | Uspešno/s | p50 | p95 | p99 | Kuhinja p95 | Kreiranje p99 | Greške | Retry |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DynamoDB | Uniforman | 1× | 40 | 40,0 | 8,56 | 44,36 | 58,34 | 15,15 | 64,2 | 0,0% | 0 |
| DynamoDB | Uniforman | 2× | 80 | 79,98 | 10,71 | 46,06 | 62,42 | 22,23 | 96,54 | 0,0% | 0 |
| DynamoDB | Uniforman | 4× | 160 | 156,91 | 24,98 | 111,71 | 214,52 | 54,27 | 359,56 | 0,0% | 0 |
| DynamoDB | Uniforman | 8× | 320 | 235,02 | 480,34 | 774,33 | 882,07 | 526,08 | 962,08 | 21,771% | 0 |
| DynamoDB | Neravnomeran | 1× | 40 | 40,0 | 6,71 | 26,01 | 41,31 | 9,84 | 85,19 | 0,0% | 0 |
| DynamoDB | Neravnomeran | 2× | 80 | 80,0 | 7,13 | 27,36 | 42,74 | 12,49 | 52,88 | 0,0% | 0 |
| DynamoDB | Neravnomeran | 4× | 160 | 156,88 | 14,41 | 59,67 | 90,18 | 29,38 | 127,5 | 0,0% | 0 |
| DynamoDB | Neravnomeran | 8× | 320 | 258,02 | 425,82 | 700,96 | 775,8 | 470,58 | 837,41 | 13,802% | 0 |
| YDB | Uniforman | 1× | 40 | 40,0 | 10,96 | 57,01 | 78,36 | 7,18 | 78,78 | 0,0% | 0 |
| YDB | Uniforman | 2× | 80 | 79,98 | 11,02 | 56,68 | 62,73 | 6,42 | 68,14 | 0,0% | 0 |
| YDB | Uniforman | 4× | 160 | 156,69 | 13,55 | 69,51 | 90,66 | 11,64 | 140,6 | 0,0% | 0 |
| YDB | Uniforman | 8× | 320 | 220,45 | 501,91 | 840,8 | 929,88 | 526,65 | 998,64 | 26,38% | 0 |
| YDB | Neravnomeran | 1× | 40 | 40,0 | 11,12 | 55,7 | 60,73 | 6,82 | 64,96 | 0,0% | 0 |
| YDB | Neravnomeran | 2× | 80 | 79,94 | 11,1 | 59,1 | 65,99 | 7,11 | 79,08 | 0,0% | 0 |
| YDB | Neravnomeran | 4× | 160 | 156,69 | 14,32 | 71,68 | 132,38 | 18,21 | 224,27 | 0,0% | 0 |
| YDB | Neravnomeran | 8× | 320 | 210,21 | 528,23 | 886,11 | 989,32 | 570,8 | 1088,8 | 29,271% | 0 |

Na 1× i 2× pragove A1 ispunilo je 8 od 8 kombinacija baze, koraka i profila. Pri 8× lokalni klijentski red se punio u oba profila. DynamoDB je odbacio 836 uniformnih i 530 neravnomernih zahteva. YDB je odbacio 1013 i 1124. Na 8× se vidi koleno lokalne propusnosti. U neravnomernom profilu r00 je nosio između 70% i 74% uspešnih čitanja kuhinje. Bez fizičkih metrika po particiji i shardu, lokalni red meri zasićenje ukupnog toka.

Uniformni p99 kreiranja na 1× iznosio je 2075,35 ms sa `localhost` i 64,2 ms u ponovljenom pokretanju sa `127.0.0.1`. Proba direktne veze ka `::1:18000` istekla je za oko 2 s, dok se IPv4 veza uspostavila. Promena utiče na mrežni put, a šema i profil ostali su isti. U JSON izveštaju je taj početni prolaz u `comparison_runs.dynamo_localhost`.

## 4. Query review

| # | Obrazac i proizvod | Trenutni oblik | Prethodni ili kontrolni dokaz | Odluka | Izmereni dokaz posle promene |
| --- | --- | --- | --- | --- | --- |
| 1 | 6. Kuhinja, DynamoDB | `Query GSI2`, najstarije prvo, limit 20 | Dijagnostički strong `Scan` s filterom pregledao 1243 elemenata, vratio 23 i prijavio 33,0 jedinica. Scan obuhvata i druge entitete. | U radnom toku koristi retki GSI2. Kontrolni Scan se pokreće samo pri merenju. | Strana od 20 otvorenih, `ScannedCount=20`, 0,5 jedinica i bez osnovnog čitanja. |
| 2 | 6. Kuhinja, YDB | `kitchen WHERE restaurant_id=$owner` | Kontrolni upit nad `orders` sa filterom po restoranu i statusu ima `FullScan`, raspon preko svih `order_id`. | Održavaj otvorene narudžbine u tabeli `kitchen`. | Plan `lookup_by: restaurant_id ($owner)` i raspon po `created_at, order_id` uz limit. |
| 3 | 5. Detalji, DynamoDB | Dva čitanja da bi detalji bili u jednom serijalizabilnom snimku | Prvo strong čitanje otkriva broj stavki. Za dve stavke sledeće čitanje traži 7 ključeva. | Zadrži dosledan snimak uz ograničenje od 20 stavki. Prati trošak ako poraste korišćenje detalja. | Local je prijavio 14,0 jedinica za `TransactGetItems`. Prvi `GetItem` se plaća zasebno. |

Kontrolni Scan i GSI koriste različitu konzistentnost, veličinu zapisa i granicu rezultata. Poređenje broja pregledanih elemenata pokazuje selektivnost, dok odnos kapaciteta pripada ovoj lokalnoj postavci. Lista kupca je u DynamoDB vratila 20 zapisa i prijavila 0,5 jedinica na GSI1. U YDB koristi samo `idx_customer/indexImplTable` po `customer_id`. Plan istorije koristi `lookup_by: order_id ($id)` i sortira po `step` u rasponu. Sirovi planovi su u [izveštaju merenja](test_run.json).

## 5. Schema-error checklist

| # | Greška | Nađena | Gde | Odluka |
| --- | --- | --- | --- | --- |
| 1 | Vreme ili brojilo vodi ključ | [ ] | 4.2, 5.1 | Vode ID-jevi vlasnika čitanja. UTC je deo sort ključa. |
| 2 | Topao ključ ili shard | [x] | 6 | r00 je projektni rizik i ciljan neravnomernim profilom. Dokaz o lokalnom zasićenju je u §3. |
| 3 | Neograničena lista unutar stavke | [ ] | 2.2 | Posebni redovi za istoriju i stavke. |
| 4 | Scan ili filter kao redovan obrazac | [x] | 4.4/6, 5.3/6 | Kontrolni oblik je namerno skenirao i odbacivao redove. Prototip koristi indeks ili primarni raspon. |
| 5 | Pravilo upisa bez mehanizma | [ ] | 4.4, 5.3 | Uslovi i serijalizabilne transakcije. |
| 6 | Suvišan ili širok indeks | [ ] | 4.3, 5.2 | Svaki indeks služi listi i projektuje podatke potrebne ekranu. |
| 7 | Previše redova ili shardova | [ ] | 4.5, 5.4 | Kreiranje najviše 44 DynamoDB akcije. YDB plaća dodatne relacije i indeks radi svežih listi. |
| 8 | Pozivalac nema deo ključa | [ ] | 4.4, 5.3 | Pristupi počinju poznatim ID-jem. Detalji izvode interne ključeve iz zaglavlja. |

## 6. Optimistic locking decision

| Entitet | Paralelni pisci | Verzija | DynamoDB uslov | YDB pristup | Test |
| --- | --- | --- | --- | --- | --- |
| Order | Kuhinja, dodela kurira, ponovljeni zahtevi | `version` od 0 do 4 | Uslov nad viđenom verzijom, stanjem i praznim kurirom kada je relevantno | Čitanje i provera verzije u serijalizabilnoj transakciji uz ograničen retry | C1, C2, C3 |
| Ključ narudžbine | Kupci/klijenti koji šalju isti ID | `request_hash` za sadržaj | Uslovni unos zaglavlja ako ključ ne postoji | Čitanje tačnog ključa i `INSERT` | C6, F1 |

Pod istim ID-jem jedan sačuvani hash potvrđuje tačan sadržaj. `version` ostaje logička zaštita za kasnije izmene pojedinačne narudžbine.

## 7. Change log

| Dizajn § | Početni razmatrani oblik | Završni oblik | Razlog |
| --- | --- | --- | --- |
| 4.4/6, 5.3/6 | Čuvati sve narudžbine u upitu kuhinje i primeniti statusni filter | DynamoDB GSI2 sa samo otvorenim narudžbinama i YDB `kitchen` | Kontrolni upit čita istoriju. Raspon čita aktivan skup. |
| 4.4/5 | Jedan `Query` preko svih DynamoDB stavki za detalje | Prvo broj stavki, zatim `TransactGetItems` | Detalji treba da imaju konzistentan odnos zaglavlja i istorije i tokom promene. |
| 4.4/2, 5.3/2 | Pri ponavljanju osloniti se samo na zauzet ključ | Poređenje trajnog hasha sadržaja pri ponavljanju | F1 potvrđuje bezbedan retry. C6 proverava različite zahteve pod istim ID-jem. |
| 5.3/2,4,7 | SDK helper implicitno zatvara pokušaj | Eksplicitni rollback kod odbijanja i SDK retry celog pokušaja | SDK je pri prvom probnom prolazu prijavljivao otvorene transakcije pri odbijanju i prekidu. |
| Test plan B1, A5 | Lokalni HTTP preko imena `localhost` | Eksplicitna IPv4 adresa i ograničen retry zatvorene konekcije | Mrežna dijagnostika i prvi restart preko IPv4 izdvojili su dva lokalna uzroka prekida. |

## 8. Decision summary

1. Prihvati šemu za provereni lokalni obim 1× i 2×. Funkcionalne provere i ciljevi latencije, grešaka i ponavljanja su ispunjeni u oba profila.
2. Ako cilj postane 320 zahteva/s, meri klijenta i server odvojeno i proveri kapacitet. Lokalno odbacivanje zahteva pojavilo se u oba profila.
3. Razmatraj podelu kuhinjskog ključa ako se u ciljanom okruženju istovremeno potvrde visok p95 kuhinje i zasićenje fizičkog ključa ili sharda. Trenutni rasponi već uklanjaju trošak čitanja istorije.
