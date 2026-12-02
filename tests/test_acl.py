from sentinel.collectors.acl import parse_acl


def test_parse_acl() -> None:
    acl = 'sentinel=arwdDxtm/sentinel,=r/sentinel,"report user"=r*w/sentinel,app=/sentinel'
    assert parse_acl(acl) == [
        ("sentinel", "INSERT,SELECT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN"),
        ("PUBLIC", "SELECT"),
        ("report user", "SELECT,UPDATE"),
        ("app", ""),
    ]
    assert parse_acl("") == []
