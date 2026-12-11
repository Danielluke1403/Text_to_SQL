import os
import re
import pandas as pd
import pyodbc
import streamlit as st
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

DRIVER = 'ODBC Driver 18 for SQL Server'
SERVER = r'.\SQLEXPRESS'
DATABASE = 'AdventureWorks2025'

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
client = OpenAI(api_key=GROQ_API_KEY, base_url="https://api.groq.com/openai/v1")

connection_string = (
    f'DRIVER={{{DRIVER}}};'
    f'SERVER={SERVER};'
    f'DATABASE={DATABASE};'
    'Trusted_Connection=yes;'
    'TrustServerCertificate=yes;'
)

@st.cache_resource
def get_connection():
    return pyodbc.connect(connection_string)

def get_all_tables(conn):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT TABLE_SCHEMA, TABLE_NAME
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_SCHEMA, TABLE_NAME
    """)
    return [f"{row.TABLE_SCHEMA}.{row.TABLE_NAME}" for row in cursor.fetchall()]

def get_schema_description(conn, tables):
    cursor = conn.cursor()
    schema_lines = []
    for full_name in tables:
        schema, table = full_name.split(".")
        cursor.execute("""
            SELECT COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
            ORDER BY ORDINAL_POSITION
        """, schema, table)
        cols = [f"{row.COLUMN_NAME} ({row.DATA_TYPE})" for row in cursor.fetchall()]
        schema_lines.append(f"{full_name}: " + ", ".join(cols))
    return "\n".join(schema_lines)

@st.cache_data
def load_schema_text():
    conn = get_connection()
    tables = get_all_tables(conn)
    return get_schema_description(conn, tables)

def is_safe_select(sql: str) -> bool:
    cleaned = sql.strip().rstrip(";")
    if not re.match(r"^\s*SELECT\b", cleaned, re.IGNORECASE):
        return False
    forbidden = ["INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "EXEC", "--", ";"]
    upper = cleaned.upper()
    return not any(word in upper for word in forbidden)

def question_to_sql(question, schema_text):
    system_prompt = f"""You are a SQL Server expert. Convert the user's question into a single
valid T-SQL SELECT query for the AdventureWorks database.

Available tables and columns:
{schema_text}

Rules:
- Return ONLY the SQL query. No explanation, no markdown fences.
- Only write SELECT statements.
- Use TOP 20 unless the question asks for something specific.
"""
    response = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ],
        temperature=0,
    )
    sql = response.choices[0].message.content.strip()
    sql = re.sub(r"^```sql|```$", "", sql, flags=re.IGNORECASE | re.MULTILINE).strip()
    return sql

# ---------------- UI ----------------
st.set_page_config(page_title="Ask AdventureWorks", page_icon="🗄️")
st.title("🗄️ Ask AdventureWorks")
st.caption("Ask a question in plain English — an LLM writes the SQL, SQL Server runs it.")

question = st.text_input("Your question", placeholder="What department is employee 5 in?")
ask = st.button("Ask")

if ask and question.strip():
    conn = get_connection()

    with st.spinner("Reading database schema..."):
        schema_text = load_schema_text()

    with st.spinner("Asking the LLM to write SQL..."):
        sql = question_to_sql(question, schema_text)

    with st.expander("Generated SQL"):
        st.code(sql, language="sql")

    if not is_safe_select(sql):
        st.error("Generated query failed the safety check. Try rephrasing your question.")
    else:
        try:
            df = pd.read_sql(sql, conn)
            if df.empty:
                st.warning("Query ran successfully but returned no rows.")
            else:
                st.subheader("Result")
                st.dataframe(df)
        except Exception as e:
            st.error(f"Query failed to run: {e}")