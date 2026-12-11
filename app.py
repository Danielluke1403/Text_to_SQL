import os
import re
import pandas as pd
import pyodbc
import streamlit as st
from openai import OpenAI
from dotenv import load_dotenv
import matplotlib.pyplot as plt
import seaborn as sns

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

def track_usage(response):
    if getattr(response, "usage", None):
        st.session_state.total_tokens += response.usage.total_tokens

def question_to_sql(question, schema_text, history=None):
    system_prompt = f"""You are a SQL Server expert. Convert the user's question into a single
valid T-SQL SELECT query for the AdventureWorks database.

Available tables and columns:
{schema_text}

The conversation may contain follow-up questions that refer back to earlier ones
(for example "what about employee 6?" or "show their manager instead").
Use the earlier turns to resolve what the user means.

Rules:
- Return ONLY the SQL query. No explanation, no markdown fences.
- Only write SELECT statements.
- If the question specifies a number (e.g. "top 5", "first 10"), use exactly that with TOP.
- If the question asks for "all", "every", or a complete list, use TOP 1000.
- Otherwise, default to TOP 100.
- If the question asks for a chart, plot, or graph, write a query that aggregates the
  data (COUNT, SUM, or AVG with GROUP BY) so the result has one row per category —
  do not return raw unaggregated rows for chart requests.
"""
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": question})

    response = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=messages,
        temperature=0,
    )
    track_usage(response)
    sql = response.choices[0].message.content.strip()
    sql = re.sub(r"^```sql|```$", "", sql, flags=re.IGNORECASE | re.MULTILINE).strip()
    return sql

def build_history(max_turns=3):
    history = []
    for msg in st.session_state.messages:
        if msg["role"] == "user":
            history.append({"role": "user", "content": msg["content"]})
        elif msg.get("sql"):
            history.append({"role": "assistant", "content": msg["sql"]})
    return history[-(max_turns * 2):]

def summarize_answer(question, df):
    if df.empty:
        return "I didn't find any matching results for that."
    preview = df.head(20).to_dict(orient="records")
    prompt = f"""The user asked: "{question}"

Query result (up to 20 rows shown, {len(df)} total):
{preview}

Write a short, natural, conversational answer to the user's question based on this data.
Do not write any code or code examples — if a chart is needed, it is generated
separately by the application. Just describe what the data shows in plain English."""
    response = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4,
    )
    track_usage(response)
    return response.choices[0].message.content.strip()

def wants_chart(question):
    keywords = ["chart", "plot", "graph", "visualize", "visualise", "bar chart"]
    return any(k in question.lower() for k in keywords)

def generate_chart(df, question):
    if df.shape[1] < 2:
        return None
    fig, ax = plt.subplots(figsize=(8, 5))
    sns.barplot(data=df, x=df.columns[0], y=df.columns[1], ax=ax)
    ax.set_title(question)
    plt.xticks(rotation=45, ha="right")
    plt.tight_layout()
    return fig

# ---------------- UI ----------------
st.set_page_config(page_title="SQL AGENT")
st.title("SQL Agent")
st.caption("Ask a question in plain English")

if "messages" not in st.session_state:
    st.session_state.messages = []
if "total_tokens" not in st.session_state:
    st.session_state.total_tokens = 0

with st.sidebar:
    if st.button("New Chat"):
        st.session_state.messages = []
        st.session_state.total_tokens = 0
        st.rerun()
    st.metric("Tokens used this session", st.session_state.total_tokens)

# Replay past messages so history stays visible across reruns
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        if msg["role"] == "user":
            st.write(msg["content"])
        else:
            with st.expander("Generated SQL"):
                st.code(msg["sql"], language="sql")
            if msg.get("error"):
                st.error(msg["error"])
            elif msg.get("df") is not None:
                if msg.get("answer"):
                    st.write(msg["answer"])
                if msg["df"].empty:
                    st.warning("Query ran successfully but returned no rows.")
                else:
                    st.dataframe(msg["df"])

# Chat bar pinned to the bottom
question = st.chat_input("Write Your query")

if question:
    history = build_history()
    st.session_state.messages.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.write(question)

    with st.chat_message("assistant"):
        with st.spinner("Thinking..."):
            conn = get_connection()
            schema_text = load_schema_text()
            sql = question_to_sql(question, schema_text, history)
        with st.expander("Generated SQL"):
            st.code(sql, language="sql")

        assistant_msg = {"role": "assistant", "sql": sql}

        if not is_safe_select(sql):
            error_text = "Generated query failed the safety check. Try rephrasing your question."
            st.error(error_text)
            assistant_msg["error"] = error_text
        else:
            try:
                df = pd.read_sql(sql, conn)
                assistant_msg["df"] = df
                if df.empty:
                    st.warning("Query ran successfully but returned no rows.")
                else:
                    with st.spinner("Writing a response..."):
                        answer = summarize_answer(question, df)
                    st.write(answer)
                    assistant_msg["answer"] = answer
                    st.dataframe(df)

                    if wants_chart(question):
                        fig = generate_chart(df, question)
                        if fig:
                            st.pyplot(fig)
            except Exception as e:
                error_text = f"Query failed to run: {e}"
                st.error(error_text)
                assistant_msg["error"] = error_text

    st.session_state.messages.append(assistant_msg)