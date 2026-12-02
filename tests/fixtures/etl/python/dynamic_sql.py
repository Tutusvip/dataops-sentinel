import psycopg2

table = "x"
conn = psycopg2.connect(host="localhost", dbname="wh", password="")
conn.cursor().execute(f"DELETE FROM {table}")
