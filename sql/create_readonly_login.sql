/*
  OPTIONAL: create a SQL login that can only READ BankFraudDW.
  Run this yourself in SSMS as an administrator. The portal never runs it.

  Afterwards set in .env:
      DB_TRUSTED_CONNECTION=false
      DB_USER=fraud_portal_reader
      DB_PASSWORD=<the password you choose below>

  SQL Server must allow "SQL Server and Windows Authentication mode"
  (Server Properties > Security), followed by a service restart.
*/

USE master;
GO
CREATE LOGIN fraud_portal_reader
    WITH PASSWORD = N'<choose-a-strong-password>',
         DEFAULT_DATABASE = BankFraudDW,
         CHECK_POLICY = ON;
GO

USE BankFraudDW;
GO
CREATE USER fraud_portal_reader FOR LOGIN fraud_portal_reader;
ALTER ROLE db_datareader ADD MEMBER fraud_portal_reader;   -- SELECT on all tables
DENY INSERT, UPDATE, DELETE, ALTER, EXECUTE TO fraud_portal_reader;
GO
