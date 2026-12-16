"""ExecuteSql request shape for old and new boto3 AWS Context models."""

from types import SimpleNamespace

from agent.context_exec import _sql_query


def _client(sql_fields):
    sql = SimpleNamespace(members={name: None for name in sql_fields})
    query = SimpleNamespace(members={"sql": sql})
    shape = SimpleNamespace(members={"query": query})
    model = SimpleNamespace(operation_model=lambda name: SimpleNamespace(input_shape=shape))
    return SimpleNamespace(meta=SimpleNamespace(service_model=model))


ARN = "arn:aws:glue:us-east-1:<ACCOUNT_ID>:table/merchandising/daily_sales"


def test_new_model_uses_tables():
    query = _sql_query(_client(["statement", "tables"]), "SELECT 1", [ARN])
    assert query == {"statement": "SELECT 1", "tables": [{"glueTableArn": ARN}]}


def test_old_model_uses_table_arn_list():
    query = _sql_query(_client(["statement", "tableArnList"]), "SELECT 1", [ARN])
    assert query == {"statement": "SELECT 1", "tableArnList": [ARN]}
