# Food delivery

Kursni projekat za slučaj C implementira sedam obrazaca pristupa podacima u DynamoDB Local i YDB.

| Materijal | Sadržaj |
| --- | --- |
| [Obrazac 1](Food_Delivery_Design.md) | Model, ključevi, indeksi, pravila upisa i topao ključ |
| [Obrazac 2](Food_Delivery_2_Test_Plan.md) | Metod merenja, testni podaci i prototip |
| [Obrazac 3](Food_Delivery_3_Results.md) | Izvršeni testovi, latencije i planovi upita |
| [Notebook](Food_delivery_prototype.ipynb) | Demonstracija sedam obrazaca i trka od 30 niti |
| [Izveštaj testa](test_run.json) | Rezultati po bazi, kapacitet i YDB planovi |
| [Detaljno objašnjenje](../doc/Food_delivery_objasnjenje.md) | Vodič kroz model, implementaciju, testove i tumačenje |

## Pokretanje iz ovog foldera

```powershell
python -m pip install -r requirements.txt
docker compose -f docker-compose.topic2.yml up -d
docker compose -f docker-compose.topic2.yml ps
python verify.py --output lokalni_rezultati.json
```

Sačekaj da YDB završi podizanje i da mu stanje u Compose listi bude `healthy`. Servisi ovog projekta koriste portove 18000 za DynamoDB i 12136 za YDB. Za pregled u pregledaču otvori [DynamoDB Admin](http://127.0.0.1:18001/) ili [YDB Schema](http://127.0.0.1:18765/monitoring/tenant/schema?name=%2Flocal). Za test jednog proizvoda koristi `--product dynamo` ili `--product ydb`.

Za test restarta i punu rampu za obe baze pokreni sledeće. Obe rampe zajedno traju nešto više od tri minuta, uz vreme za inicijalizaciju i ostale provere.

```powershell
python verify.py --restart --ramp-seconds 12 --output lokalni_rezultati.json
```

Opcija `--restart` restartuje servise ovog Compose projekta, jedan po jedan. Testne tabele imaju nasumične prefikse i uklanjaju se po završetku. Notebook koristi isti kod i u poslednjoj ćeliji uklanja svoje tabele. Za zaustavljanje testnih kontejnera uz očuvanje volume-a koristi `docker compose -f docker-compose.topic2.yml stop`.
