/*
  Pomocne tabulky aplikace Cestovni prikazy v ostre databazi Helios001.
  Struktura odpovida Helios002 (tabulky, vychozi hodnoty, primarni klice, index).

  Spustit v SQL Server Management Studiu pod uctem s pravem vytvaret tabulky
  v Helios001 a cist dbo.vok_CPImportNastaveni v Helios002 (oba na stejnem serveru).
  Skript lze spustit opakovane, existujici tabulky a nastaveni neprepisuje.

  Poradi: 1. tento skript, 2. pohledy a procedura z Helios002,
          3. docs/helios001-zynaptec-permissions.sql
*/

USE Helios001;
GO

-- 1. Cestaky k importu (plni je aplikace, cte je Helios)
IF OBJECT_ID(N'dbo.vok_CPImportCestaky', N'U') IS NULL
BEGIN
  CREATE TABLE dbo.vok_CPImportCestaky (
    ImportId uniqueidentifier NOT NULL CONSTRAINT PK_vok_CPImportCestaky PRIMARY KEY,
    CisloCestovnihoPrikazu nvarchar(20) NOT NULL,
    StavAplikace nvarchar(30) NOT NULL,
    ExportStatus nvarchar(30) NOT NULL,
    SchvalenoDne datetime2(0) NULL,
    OdeslanoDne datetime2(0) NULL,
    CisloZamestnance int NOT NULL,
    OsobniCisloVAplikaci nvarchar(30) NOT NULL,
    OsobniCisloOverenoVErp bit NOT NULL CONSTRAINT DF_vok_CPImportCestaky_OsobniCisloOverenoVErp DEFAULT (0),
    Zamestnanec nvarchar(255) NULL,
    Email nvarchar(255) NULL,
    Organizace nvarchar(255) NULL,
    StrediskoZamestnance nvarchar(30) NULL,
    StrediskoNazev nvarchar(255) NULL,
    Utvar nvarchar(255) NULL,
    UcelCesty nvarchar(max) NULL,
    CilCesty nvarchar(60) NULL,
    CilCestyPlnyText nvarchar(255) NULL,
    NavstiveneFirmy nvarchar(255) NULL,
    Spolucestujici nvarchar(255) NULL,
    DatVystDokl datetime2(0) NULL,
    DatCasPocatek datetime2(0) NULL,
    DatCasKonec datetime2(0) NULL,
    Stredisko nvarchar(30) NULL,
    TypCesty nchar(1) NULL,
    TypDopravy nchar(1) NULL,
    SPZ nvarchar(20) NULL,
    KMCelkem decimal(19, 6) NULL,
    KMZahr decimal(19, 6) NULL,
    Spotreba decimal(19, 6) NULL,
    CenaL decimal(19, 6) NULL,
    SazbaKM decimal(19, 6) NULL,
    PHMKc decimal(19, 6) NULL,
    CelkemPHM decimal(19, 6) NULL,
    CelkemDiety decimal(19, 6) NULL,
    CelkemNaklady decimal(19, 6) NULL,
    CelkemNahrady decimal(19, 6) NULL,
    CelkemPrepocet decimal(19, 6) NULL,
    MenaPrepocet nvarchar(3) NULL,
    KurzPrepocet decimal(19, 6) NULL,
    HodinCelkem decimal(19, 6) NULL,
    Zaloha decimal(19, 6) NULL,
    DoplatekNeboVratka decimal(19, 6) NULL,
    DoplatekNeboVratkaZaokrouhlene decimal(19, 6) NULL,
    IsActive bit NOT NULL CONSTRAINT DF_vok_CPImportCestaky_IsActive DEFAULT (1),
    SyncBatchId uniqueidentifier NULL,
    SyncedAt datetime2(0) NOT NULL CONSTRAINT DF_vok_CPImportCestaky_SyncedAt DEFAULT (sysdatetime()),
    ImportStartedAt datetime2(0) NULL,
    ImportFinishedAt datetime2(0) NULL,
    HeliosCestakId int NULL,
    ImportError nvarchar(max) NULL,
    PayloadJson nvarchar(max) NULL
  );
  PRINT N'Tabulka dbo.vok_CPImportCestaky vytvorena.';
END
ELSE
  PRINT N'Tabulka dbo.vok_CPImportCestaky uz existuje.';
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE object_id = OBJECT_ID(N'dbo.vok_CPImportCestaky')
    AND name = N'IX_vok_CPImportCestaky_KImportu'
)
BEGIN
  CREATE INDEX IX_vok_CPImportCestaky_KImportu
  ON dbo.vok_CPImportCestaky (IsActive, ExportStatus, SchvalenoDne DESC, CisloCestovnihoPrikazu);
  PRINT N'Index IX_vok_CPImportCestaky_KImportu vytvoren.';
END
GO

-- 2. Nastaveni importu (URL aplikace a token pro zpetne hlaseni vysledku)
IF OBJECT_ID(N'dbo.vok_CPImportNastaveni', N'U') IS NULL
BEGIN
  CREATE TABLE dbo.vok_CPImportNastaveni (
    Klic nvarchar(100) NOT NULL CONSTRAINT PK_vok_CPImportNastaveni PRIMARY KEY,
    Hodnota nvarchar(max) NULL,
    Popis nvarchar(255) NULL,
    UpdatedAt datetime2(0) NOT NULL CONSTRAINT DF_vok_CPImportNastaveni_UpdatedAt DEFAULT (sysdatetime())
  );
  PRINT N'Tabulka dbo.vok_CPImportNastaveni vytvorena.';
END
ELSE
  PRINT N'Tabulka dbo.vok_CPImportNastaveni uz existuje.';
GO

-- 3. Nastaveni zkopirovat z Helios002 (jen chybejici klice, existujici se neprepisuji)
INSERT INTO dbo.vok_CPImportNastaveni (Klic, Hodnota, Popis)
SELECT src.Klic, src.Hodnota, src.Popis
FROM Helios002.dbo.vok_CPImportNastaveni AS src
WHERE NOT EXISTS (
  SELECT 1 FROM dbo.vok_CPImportNastaveni AS dst WHERE dst.Klic = src.Klic
);
PRINT N'Zkopirovano nastaveni: ' + CAST(@@ROWCOUNT AS nvarchar(10)) + N' radku.';
GO

-- 4. Kontrola (token se nevypisuje)
SELECT Klic,
       CASE WHEN Klic LIKE N'%Token%' THEN N'***' ELSE Hodnota END AS Hodnota,
       UpdatedAt
FROM dbo.vok_CPImportNastaveni
ORDER BY Klic;

SELECT name AS Tabulka, create_date
FROM sys.tables
WHERE name IN (N'vok_CPImportCestaky', N'vok_CPImportNastaveni');
GO
