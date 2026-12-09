/*
  Opravneni uzivatele zynaptec v ostre databazi Helios001.

  Spustit v SQL Server Management Studiu pod uctem s pravem spravovat
  uzivatele a opravneni (sysadmin nebo db_owner v Helios001).

  Predpoklad: v Helios001 uz existuji objekty zkopirovane z Helios002
  (tabulky vok_CPImportCestaky, vok_CPImportNastaveni, pohledy hvw_vok_Oresi_CP*,
  vok_CPImportCestaky* a procedura vok_Oresi_ImportCestaku).

  Aplikace (uzivatel zynaptec) potrebuje jen:
    - cist 5 pohledu se zamestnanci, vozidly, kurzy, zahranicnim stravnym a nakladovymi kody
    - zapisovat schvalene cestaky do pomocne tabulky dbo.vok_CPImportCestaky (MERGE + UPDATE)
    - cist pohled dbo.vok_CPImportCestakyKImportu (pocet cestaku k importu)

  Do tabulek Heliosu (TabICestak, TabICestaUsek, ...) zynaptec primo nezapisuje.
  Cestaky zaklada procedura dbo.vok_Oresi_ImportCestaku, kterou spousti uzivatel Heliosu.
  Pohledy vlastni dbo, takze diky ownership chainingu nejsou potreba prava na podkladove tabulky.
*/

USE Helios001;
GO

SET NOCOUNT ON;

-- 1. Databazovy uzivatel pro existujici login zynaptec
IF SUSER_ID(N'zynaptec') IS NULL
  THROW 50001, N'Login zynaptec na serveru neexistuje.', 1;

IF DATABASE_PRINCIPAL_ID(N'zynaptec') IS NULL
BEGIN
  CREATE USER [zynaptec] FOR LOGIN [zynaptec] WITH DEFAULT_SCHEMA = dbo;
  PRINT N'Uzivatel zynaptec vytvoren.';
END
ELSE
  PRINT N'Uzivatel zynaptec uz existuje.';
GO

-- 2. Minimalni opravneni
DECLARE @grants TABLE (ObjectName sysname, Permissions nvarchar(100));
INSERT INTO @grants (ObjectName, Permissions) VALUES
  (N'hvw_vok_Oresi_CPUzivatele',   N'SELECT'),
  (N'hvw_vok_Oresi_CPAuta',        N'SELECT'),
  (N'hvw_vok_Oresi_CPKL',          N'SELECT'),
  (N'hvw_vok_Oresi_CPCestDZ',      N'SELECT'),
  (N'hvw_vok_Oresi_CPNaklKod',     N'SELECT'),
  (N'vok_CPImportCestaky',         N'SELECT, INSERT, UPDATE'),
  (N'vok_CPImportCestakyKImportu', N'SELECT');

DECLARE @name sysname, @perm nvarchar(100), @sql nvarchar(400), @missing int = 0;
DECLARE grant_cursor CURSOR LOCAL FAST_FORWARD FOR SELECT ObjectName, Permissions FROM @grants;
OPEN grant_cursor;
FETCH NEXT FROM grant_cursor INTO @name, @perm;
WHILE @@FETCH_STATUS = 0
BEGIN
  IF OBJECT_ID(N'dbo.' + QUOTENAME(@name)) IS NULL
  BEGIN
    PRINT N'CHYBI objekt dbo.' + @name + N' - nejdriv ho zkopiruj z Helios002.';
    SET @missing += 1;
  END
  ELSE
  BEGIN
    SET @sql = N'GRANT ' + @perm + N' ON dbo.' + QUOTENAME(@name) + N' TO [zynaptec];';
    EXEC sys.sp_executesql @sql;
    PRINT N'OK  ' + @perm + N' ON dbo.' + @name;
  END
  FETCH NEXT FROM grant_cursor INTO @name, @perm;
END
CLOSE grant_cursor;
DEALLOCATE grant_cursor;

IF @missing > 0
  PRINT N'POZOR: ' + CAST(@missing AS nvarchar(10)) + N' objektu chybi, skript po zkopirovani spust znovu.';
GO

-- 3. Kontrola: zynaptec nesmi mit nic navic (role ani dalsi prava)
SELECT r.name AS RoleZynaptec
FROM sys.database_role_members m
JOIN sys.database_principals r ON r.principal_id = m.role_principal_id
WHERE m.member_principal_id = DATABASE_PRINCIPAL_ID(N'zynaptec');

SELECT dp.permission_name, dp.state_desc, dp.class_desc,
       OBJECT_SCHEMA_NAME(dp.major_id) AS SchemaName, OBJECT_NAME(dp.major_id) AS ObjectName
FROM sys.database_permissions dp
WHERE dp.grantee_principal_id = DATABASE_PRINCIPAL_ID(N'zynaptec')
ORDER BY ObjectName, dp.permission_name;
GO
