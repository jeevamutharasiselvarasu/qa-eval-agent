-- Agreed structure of the customer dimension (target of the standalone sample)
CREATE TABLE dbo.[CUSTOMER_DIM] (
    [CUST_ID]      VARCHAR(10)   NOT NULL PRIMARY KEY,
    [FIRST_NAME]   VARCHAR(50)   NOT NULL,
    [LAST_NAME]    VARCHAR(50)   NOT NULL,
    [EMAIL]        VARCHAR(120)  NOT NULL,
    [SEGMENT]      VARCHAR(20)   NULL,
    [CREDIT_LIMIT] DECIMAL(9,2)  NOT NULL,
    [JOINED_ON]    DATE          NULL,
    [LOAD_TS]      DATETIME2     NOT NULL
);
