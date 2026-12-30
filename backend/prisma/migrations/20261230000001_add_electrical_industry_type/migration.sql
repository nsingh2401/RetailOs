-- ELECTRICAL has master data and Flutter support but was missing from the store industry enum
ALTER TYPE "industry_type" ADD VALUE IF NOT EXISTS 'ELECTRICAL';
