-- ERP veritabanı için yalnızca okuma yetkili kullanıcı (veritabanı yöneticiniz çalıştırır).
-- Bağlayıcı bu dosyayı ÇALIŞTIRMAZ; yalnızca örnektir. Şifreyi kendiniz belirleyin.

-- Microsoft SQL Server
-- CREATE LOGIN hmut_reader WITH PASSWORD = '<güçlü-şifre>';
-- USE <ERP_VERITABANI>;
-- CREATE USER hmut_reader FOR LOGIN hmut_reader;
-- ALTER ROLE db_datareader ADD MEMBER hmut_reader;

-- PostgreSQL
-- CREATE ROLE hmut_reader LOGIN PASSWORD '<güçlü-şifre>';
-- GRANT CONNECT ON DATABASE <erp> TO hmut_reader;
-- GRANT USAGE ON SCHEMA public TO hmut_reader;
-- GRANT SELECT ON ALL TABLES IN SCHEMA public TO hmut_reader;
-- ALTER ROLE hmut_reader SET default_transaction_read_only = on;

-- MySQL / MariaDB
-- CREATE USER 'hmut_reader'@'%' IDENTIFIED BY '<güçlü-şifre>';
-- GRANT SELECT ON <erp>.* TO 'hmut_reader'@'%';
