# Uživatelský manuál - Aplikace Cestovní příkazy

**Verze:** 2.0
**Datum:** 10. 12. 2026
**Organizace:** Oresi United Kitchens

---

## Obsah

1. [Jak to celé funguje](#1-jak-to-celé-funguje)
2. [Přihlášení a profil](#2-přihlášení-a-profil)
3. [Žádost o cestu](#3-žádost-o-cestu)
4. [Cestovní příkaz](#4-cestovní-příkaz)
5. [Předání ke schválení a vrácení do úprav](#5-předání-ke-schválení-a-vrácení-do-úprav)
6. [Pro schvalovatele](#6-pro-schvalovatele)
7. [Pro účetní](#7-pro-účetní)
8. [Pro definitivního schvalovatele](#8-pro-definitivního-schvalovatele)
9. [Pro administrátory](#9-pro-administrátory)
10. [Stavy žádostí a příkazů](#10-stavy-žádostí-a-příkazů)
11. [Často kladené otázky](#11-často-kladené-otázky)

---

## 1. Jak to celé funguje

Aplikace Cestovní příkazy slouží k evidenci a vyúčtování služebních cest. Celý postup má čtyři kroky:

1. **Žádost o cestu** – před cestou ji vyplníš a pošleš schvalovateli. Ten ji schválí a určí maximální dopravné.
2. **Cestovní příkaz** – ze schválené žádosti založíš cestovní příkaz a po cestě do něj zapíšeš jízdy, výdaje a doklady.
3. **Schválení příkazu** – příkaz projde třemi kroky:
   1. **Kontrola účetní** – účetní zkontroluje výpočet a doklady,
   2. **Předschválení vedoucím** – schvalovatel, kterého jsi u příkazu vybral(a),
   3. **Definitivní schválení** – definitivní schvalovatel.
4. **Helios** – definitivně schválený příkaz se předá do účetnictví. Účetní si ho převezme v Heliosu a příkaz dostane stav **Předáno do účetnictví**.

O každém kroku tě aplikace informuje e-mailem.

### 1.1 Hlavní obrazovka

- **Horní lišta** (na mobilu dole) – přepínání mezi částmi aplikace.
- **Levý panel** – seznam příkazů, žádostí nebo úkolů ke schválení.
- **Hlavní panel** – detail vybraného příkazu nebo žádosti.
- **Tlačítko ?** vpravo dole – stručná nápověda přímo v aplikaci.

Tlačítka v liště:

| Tlačítko | Kdo ho vidí | K čemu slouží |
|---|---|---|
| **Příkazy** | všichni | tvoje cestovní příkazy |
| **Žádosti** | všichni | tvoje žádosti o cestu |
| **Schvalování** | schvalovatelé, účetní, definitivní schvalovatelé | úkoly ke schválení, číslo ukazuje, kolik jich čeká |
| **Můj profil** | všichni | tvoje údaje, výchozí schvalovatel a vozidla |
| **Uživatelé** | administrátoři | správa uživatelů a rolí |
| **Vzory** | všichni | vzorové cestovní příkazy |
| **Manuál** | všichni | tento manuál |
| **Tisk** | všichni | tisk nebo uložení příkazu do PDF |

Na mobilu jsou méně používaná tlačítka schovaná pod **Další**.

---

## 2. Přihlášení a profil

### 2.1 Přihlášení

Do aplikace se přihlašuješ **stejným jménem a heslem, jakým se přihlašuješ do Orcy nebo Heliosu**. Žádný zvláštní účet si nezakládáš – uživatelé se do aplikace načítají z Heliosu automaticky.

1. Otevři aplikaci v prohlížeči.
2. Zadej **uživatelské jméno do Orcy nebo Heliosu** (obvykle jméno.příjmení bez diakritiky, např. jan.novak).
3. Zadej **heslo do Orcy nebo Heliosu**.
4. Klikni na **Přihlásit se**.

Heslo se mění v Orce nebo Heliosu, ne v této aplikaci. Když se nemůžeš přihlásit, obrať se na IT Oresi: it@oresi.cz, tel. 323 666 272.

Odhlásíš se tlačítkem **Odhlásit** v liště.

### 2.2 Můj profil

V **Můj profil** si nastavíš údaje, které se předvyplňují do každého nového cestovního příkazu:

- **Moje údaje pro příkaz** – jméno, e-mail, organizace, osobní číslo, středisko, útvar, telefon, pracovní doba a bydliště,
- **Schvalování** – **výchozí schvalovatel**, který se předvyplní do nových žádostí a příkazů,
- **Moje vozidla** – auta, kterými jezdíš na služební cesty.

Změny ulož tlačítkem **Uložit profil**. Projeví se v nově zakládaných příkazech, už odeslané příkazy se nemění.

**Synchronizace s ERP** (vedle osobního čísla) načte tvoje údaje a přidělená vozidla z Heliosu podle osobního čísla. Údaje v profilu se tím přepíšou údaji z Heliosu.

### 2.3 Vozidla

Pokud jezdíš na služební cesty vlastním autem, přidej ho v **Můj profil → Moje vozidla → Přidat vozidlo**. Vyplň:

- **Tovární značka / typ** a **SPZ**,
- **obsah motoru**,
- **palivo** a **spotřebu na 100 km** (u hybridů i druhou energii),
- případně přilož **doklady k vozidlu** (např. OTP, max. 10 MB).

Vozidla přidělená v Heliosu se do profilu načtou samy.

---

## 3. Žádost o cestu

Každá služební cesta začíná žádostí. Bez schválené žádosti cestovní příkaz založit nejde.

### 3.1 Vytvoření žádosti

1. V liště klikni na **Žádosti** a potom na **Nová žádost**.
2. Vyplň:
   - **Cíl cesty** – kam jedeš,
   - **Odjezd** a **Příjezd** – datum a čas,
   - **Doprava** – vlastní vozidlo, služební vozidlo, veřejná doprava nebo jiné,
   - **Schvalovatel** – kdo žádost schválí (předvyplní se výchozí schvalovatel z profilu),
   - **Důvod cesty**.
3. Rozepsanou žádost si můžeš uložit tlačítkem **Uložit rozepsané**.
4. Hotovou žádost pošli tlačítkem **Odeslat ke schválení**.

### 3.2 Po odeslání

- Schvalovatel dostane e-mail a žádost uvidí v části **Schvalování**.
- Při schválení určí **maximální dopravné** (jízdné a palivo dohromady). Uvidíš ho v žádosti i v cestovním příkazu.
- Pokud žádost zamítne, musí uvést důvod. Ten ti přijde e-mailem.

---

## 4. Cestovní příkaz

### 4.1 Založení příkazu

Cestovní příkaz se zakládá **vždy ze schválené žádosti o cestu**. K jedné žádosti patří jen jeden příkaz.

1. Otevři **Žádosti** a vyber schválenou žádost.
2. Klikni na **+ Založit cestovní příkaz**.
3. Příkaz se otevře v části **Příkazy**. Cíl, účel a termín cesty se převezmou ze žádosti.

Další možnosti:

- Když v **Příkazech** nemáš vybraný žádný příkaz, můžeš použít tlačítko **Založit cestovní příkaz**. Aplikace nabídne schválené žádosti, ke kterým ještě příkaz není.
- **Duplikovat** (v hlavičce otevřeného příkazu) zkopíruje jízdy a výdaje do nového příkazu. Je potřeba vybrat schválenou žádost bez příkazu.
- **Vzory → Použít jako základ** vytvoří příkaz z vzorového příkazu (viz [4.8](#48-vzorové-cestovní-příkazy)).

Rozpracovaný příkaz se **ukládá průběžně sám**. Stav uložení vidíš v hlavičce příkazu.

### 4.2 Karty příkazu

Příkaz se vyplňuje na kartách:

| Karta | Co obsahuje |
|---|---|
| **Cesta** | místo jednání, účel, navštívené firmy, spolucestující, předpokládané výdaje, záloha, datum vyúčtování a **schvalovatel tohoto příkazu** |
| **Zaměstnanec** | tvoje údaje (předvyplněné z profilu) |
| **Jízdy a výdaje** | jednotlivé jízdy, stravné a výdaje |
| **Vozidlo** | údaje o autě – jen když jedeš vlastním nebo služebním vozidlem |
| **Doklady** | přílohy (účtenky, faktury, jízdenky) |
| **Souhrn** | přehled náhrad a částka k výplatě nebo k vrácení |
| **Sazby** | sazby podle vyhlášky MPSV použité pro výpočet |

**Začátek a konec cesty** se doplňují podle jízd.

### 4.3 Jízdy a výdaje

Cestu zapiš jako jednotlivé jízdy (např. tam a zpět). U každé jízdy vyplň:

- **Odjezd** a **Příjezd** – datum a čas,
- **Odkud** a **Kam**,
- **Firma / místo** a **Účel**,
- **Doprava** – vlastní vozidlo, služební vozidlo, veřejná doprava nebo jiné,
- **Kde jízda proběhla**:
  - **V Česku** – počítá se tuzemské stravné,
  - **V zahraničí** – počítá se zahraniční stravné (viz [4.5](#45-zahraniční-cesta)),
  - **Soukromá část** – soukromá část cesty, neproplácí se,
- **Kilometry** – u vlastního vozidla podle nich vznikne náhrada,
- **Jízdné**, **Ubytování** a **Další výdaje** (parkovné, dálnice apod.) podle dokladů.

Další jízdu přidáš tlačítkem **Přidat další jízdu**.

### 4.4 Stravné

Stravné se počítá samo podle délky cesty v jednotlivých dnech a podle sazeb vyhlášky MPSV (pásma 5–12 hodin, 12–18 hodin a nad 18 hodin). Aktuální částky najdeš na kartě **Sazby**.

Pokud jsi měl(a) jídlo zdarma, zaškrtni v tabulce dnů u jízdy **Snídaně**, **Oběd** nebo **Večeře**. Stravné se za každé takové jídlo krátí podle vyhlášky.

### 4.5 Zahraniční cesta

1. U jízdy v zahraničí nastav **Kde jízda proběhla → V zahraničí**.
2. Vyber **zemi**. Měna, sazba zahraničního stravného i kurz se doplní automaticky z Heliosu.
3. Výdaje zapiš do polí v cizí měně, např. **Jízdné (EUR)**, **Ubytování (EUR)**, **Ostatní (EUR)**. Na koruny se přepočtou samy.

Část cesty po Česku (např. cestu na hranice) zapiš jako samostatnou jízdu **V Česku**.

### 4.6 Vozidlo

Karta **Vozidlo** se řídí dopravou, kterou máš u jízd:

- **Vlastní vozidlo** – vyber uložené vozidlo z profilu (**Použít uložené vozidlo**) nebo vyplň údaje ručně: značku, SPZ, obsah motoru, spotřebu a sazbu za km. Cenu paliva můžeš počítat **Dle vyhlášky**, nebo **Dle dokladu**. Náhrada = základní sazba za km + náhrada za palivo.
- **Služební vozidlo** – vyplň jen **SPZ služebního vozidla**. Náhrada za km se nepočítá.
- **Bez auta** (vlak, autobus, letadlo…) – karta je neaktivní a do Heliosu se žádné vozidlo nepředává.

### 4.7 Doklady

Na kartě **Doklady** přidáš přílohu tlačítkem **+ Přidat přílohu**. Vyplň typ dokladu, typ výdaje, datum, částku, měnu a popis a vyber soubor (obrázek, PDF, Word, Excel, max. 10 MB). Ulož tlačítkem **Uložit přílohu**.

### 4.8 Vzorové cestovní příkazy

V části **Vzory** najdeš vzorově vyplněný tuzemský a zahraniční příkaz. Ukazují, jak správně zapsat jízdy, stravné, náhrady za km i kurz.

Tlačítko **Použít jako základ** vytvoří nový příkaz předvyplněný jízdami ze vzoru. I tady je potřeba vybrat schválenou žádost bez příkazu. Data a kilometry pak uprav podle skutečnosti.

### 4.9 Tisk a PDF

Otevři příkaz a klikni v liště na **Tisk**. V dialogu tisku prohlížeče můžeš zvolit tiskárnu nebo **Uložit jako PDF**.

---

## 5. Předání ke schválení a vrácení do úprav

### 5.1 Předání ke schválení

Až máš vše vyplněné, klikni v hlavičce příkazu na **Předat ke schválení**. Aplikace zkontroluje, že je vybraný schvalovatel. Vlastní příkaz si schválit nemůžeš.

Příkaz pak postupně projde:

1. **Kontrolou účetní**,
2. **Předschválením vedoucím** (schvalovatel z karty Cesta),
3. **Definitivním schválením**.

Během schvalování příkaz upravovat nemůžeš.

### 5.2 Když ti příkaz někdo vrátí

Účetní, vedoucí i definitivní schvalovatel ti mohou příkaz **vrátit k doplnění** s komentářem. Příkaz se vrátí do stavu **Rozpracováno**, v seznamu bude označený a nahoře v detailu uvidíš, co je potřeba opravit. Po opravě ho znovu předej ke schválení – projde celým schvalováním znovu.

### 5.3 Vrácení do úprav

Pokud v odeslaném příkazu najdeš chybu, můžeš si ho sám vrátit tlačítkem **Vrátit do úprav** v hlavičce příkazu. Jde to ve stavech **Ke schválení / Kontrola účetní**, **Předschváleno**, **Schváleno** i **Zamítnuto**.

- Rozběhnuté schvalování se zruší a příkaz se vrátí do stavu **Rozpracováno**.
- U schváleného příkazu se zároveň stáhne z předání do Heliosu.
- Po opravě ho znovu předej ke schválení – projde celým schvalováním znovu.

Příkaz, který už si účetní převzala do Heliosu (**Předáno do účetnictví**), vrátit nejde.

---

## 6. Pro schvalovatele

### 6.1 Schvalování

V liště klikni na **Schvalování**. Číslo u tlačítka ukazuje, kolik úkolů čeká. Najdeš tu:

- **Žádosti o cestu**, které ti zaměstnanci poslali,
- **Cestovní příkazy** čekající na tvoje předschválení,
- **Upozornění** a přehled (počet příkazů, částka k proplacení, položky po termínu).

Seznam obnovíš tlačítkem **Obnovit**.

### 6.2 Žádosti o cestu

U žádosti zkontroluj cíl, termín, dopravu a důvod cesty a:

- **Schválit** – před schválením musíš vyplnit **maximální dopravné** (např. 2 000 Kč),
- **Zamítnout** – musíš napsat důvod, žadatel ho dostane e-mailem.

### 6.3 Předschválení cestovního příkazu

U příkazu klikni na **Zkontrolovat**. Uvidíš jízdy, výdaje, doklady, výpočet a porovnání s maximálním dopravným ze žádosti. Potom zvol:

- **Předschválit** – příkaz jde k definitivnímu schválení,
- **Vrátit k doplnění** – s povinným komentářem, příkaz se vrátí žadateli do úprav,
- **Zamítnout** – s povinným důvodem.

---

## 7. Pro účetní

Jako účetní děláš první kontrolu každého odeslaného příkazu. Úkoly vidí všichni uživatelé s rolí **Účetní** a vyřídit je stačí jednomu z nich. Nová účetní uvidí čekající příkazy hned po přidělení role.

### 7.1 Kontrola účetní

1. V **Schvalování** vyber příkaz v kroku **Kontrola účetní** a klikni na **Zkontrolovat**.
2. Zkontroluj doklady, částky, stravné, náhradu za km, středisko a u zahraničních cest kurzy.
3. Drobnosti můžeš opravit sama tlačítkem **Upravit před schválením** a příkaz pak znovu předat ke schválení.
4. Rozhodni:
   - **Schválit kontrolu účetní** – příkaz jde vedoucímu k předschválení,
   - **Vrátit k doplnění** – s povinným komentářem, příkaz se vrátí žadateli.

### 7.2 Převzetí do Heliosu

Definitivně schválené příkazy se automaticky objeví v přehledu příkazů k importu v Heliosu (včetně dokladů a údajů o vozidle). Import provedeš v Heliosu. Po převzetí se příkaz v aplikaci označí **Předáno do účetnictví** a dál se už nemění.

U cest bez auta se do Heliosu SPZ ani údaje o palivu nepředávají. U služebního vozidla se předá jen jeho SPZ.

---

## 8. Pro definitivního schvalovatele

Definitivní schvalovatel (role **Definitivní schvalovatel**) dělá poslední krok schválení. Teprve potom jde příkaz do Heliosu.

1. V **Schvalování** vyber příkaz v kroku **Definitivní schválení** a klikni na **Zkontrolovat**.
2. Rozhodni:
   - **Definitivně schválit** – příkaz je schválený a připravený k převzetí do Heliosu,
   - **Vrátit k doplnění** – s povinným komentářem,
   - **Zamítnout** – s povinným důvodem.

Vlastní příkaz definitivně schválit nemůžeš. Nemůže ho schválit ani ten, kdo ho předschválil – musí ho schválit někdo jiný s touto rolí.

---

## 9. Pro administrátory

### 9.1 Správa uživatelů

V liště klikni na **Uživatelé**. Uživatele najdeš polem **Hledat uživatele**. Uživatelé z Heliosu se do aplikace načítají automaticky, ručně zakládáš jen účty mimo Helios (**Nový uživatel**).

U uživatele nastavíš:

- **Účet a role** – jméno, e-mail, login, **Aktivní účet** a role:
  - **Zaměstnanec** – zakládá žádosti a příkazy,
  - **Schvalovatel** – schvaluje žádosti a předschvaluje příkazy,
  - **Účetní** – kontroluje příkazy jako první krok schválení,
  - **Definitivní schvalovatel** – definitivně schvaluje příkazy před Heliosem,
  - **Administrátor** – spravuje uživatele,
- **Heslo / Nové heslo** – jen u účtů mimo Helios. U uživatelů z Heliosu je místo hesla uvedeno, že se přihlašují heslem do Orcy / Heliosu,
- **Údaje do cestovního příkazu** – organizace, osobní číslo, středisko, útvar, telefon, pracovní doba, výchozí doprava, bydliště,
- **Výchozí schvalování** – výchozí schvalovatel, manažer a účetní,
- **Vozidla zaměstnance**.

Uživatele, který už nepracuje, nemaž – zruš mu **Aktivní účet**. Jeho příkazy v aplikaci zůstanou.

Úkoly ke schválení se přepočítávají podle aktuálních rolí. Když přidáš roli Účetní nebo Definitivní schvalovatel, nový uživatel hned uvidí čekající příkazy.

### 9.2 Sazby

Sazby stravného, náhrady za km a cen paliv podle vyhlášky MPSV jsou na kartě **Sazby** v příkazu. Tlačítkem **Zkontrolovat vyhlášku na MPSV** ověříš, jestli nevyšla nová vyhláška. Zahraniční stravné a kurzy se berou z Heliosu.

---

## 10. Stavy žádostí a příkazů

### 10.1 Žádost o cestu

```
Rozpracováno → Ke schválení → Schváleno
                            → Zamítnuto
```

### 10.2 Cestovní příkaz

```
Rozpracováno → Kontrola účetní → Ke schválení → Předschváleno → Schváleno → Předáno do účetnictví
      ↑               │                │               │             │
      └───────────────┴── vrácení k doplnění nebo vrácení do úprav ──┘
                                       │               │
                                       └── Zamítnuto ──┘
```

| Stav | Význam |
|---|---|
| **Rozpracováno** | příkaz připravuješ, můžeš ho volně upravovat |
| **Kontrola účetní** | čeká na kontrolu účetní |
| **Ke schválení** | čeká na předschválení vedoucím |
| **Předschváleno** | vedoucí předschválil, čeká na definitivní schválení |
| **Schváleno** | definitivně schváleno, připraveno k převzetí do Heliosu |
| **Předáno do účetnictví** | účetní příkaz převzala do Heliosu, dál se nemění |
| **Zamítnuto** | příkaz nebyl schválen, důvod přišel e-mailem |

### 10.3 Vyhledávání a filtr

Nad seznamem příkazů je pole **Hledat** (číslo, jméno, účel, cíl, středisko – nezáleží na velikosti písmen ani diakritice) a filtr **Stav**. Příkazy jsou seřazené od naposledy upraveného.

---

## 11. Často kladené otázky

**Musím si zakládat účet?**
Ne. Přihlásíš se jménem a heslem do Orcy nebo Heliosu.

**Zapomněl(a) jsem heslo.**
Heslo se mění v Orce nebo Heliosu. Když si nevíš rady, napiš na it@oresi.cz nebo volej 323 666 272.

**Můžu založit cestovní příkaz bez žádosti?**
Ne. Nejdřív musí být schválená žádost o cestu.

**Můžu upravit příkaz, který jsem už odeslal(a)?**
Ano, tlačítkem **Vrátit do úprav** – dokud ho účetní nepřevzala do Heliosu. Po opravě ho znovu předej ke schválení.

**Proč je karta Vozidlo šedá?**
Protože u žádné jízdy nemáš vlastní ani služební vozidlo. Vozidlo se vyplňuje jen u cest autem.

**Jak poznám, kde se můj příkaz schvaluje?**
Podle stavu v seznamu a v hlavičce příkazu (Kontrola účetní, Ke schválení, Předschváleno, Schváleno). Při každém kroku dostaneš e-mail.

**Co když jsem měl(a) jídlo zdarma?**
Zaškrtni ho v tabulce dnů u jízdy (snídaně, oběd, večeře). Stravné se krátí podle vyhlášky.

**Jaký kurz se použije u zahraniční cesty?**
Kurz z Heliosu k datu jízdy. Vidíš ho u jízdy i na kartě Cesta.

**Ztratil(a) jsem rozpracovaný příkaz.**
Příkazy se ukládají na server. Najdeš ho v **Příkazech** ve stavu Rozpracováno na jakémkoli počítači.

**Aplikace se chová divně.**
Obnov stránku klávesami Ctrl+F5. Když to nepomůže, kontaktuj IT podporu.

---

## Kontakt a podpora

**IT Oresi:** it@oresi.cz, tel. 323 666 272

**Vývojář aplikace:** Zynaptec, www.zynaptec.cz

---

_Verze 2.0 | © 2026 Oresi United Kitchens | Vytvořil: Zynaptec_
