import pytest
from sqlalchemy import func, select, text

from clinicas.db import PapelInseguroError, system_session, tenant_session, verificar_papel_seguro
from clinicas.models import Procedimento


def test_tenant_so_ve_os_proprios_dados(empresas):
    with tenant_session(empresas["a"]) as s:
        ids = set(s.scalars(select(Procedimento.empresa_id)))
    assert ids == {empresas["a"]}


def test_sem_tenant_nao_ve_nada(empresas):
    with system_session() as s:
        assert s.scalar(select(func.count()).select_from(Procedimento)) == 0


def test_nao_grava_em_outro_tenant(empresas):
    with pytest.raises(Exception, match="row-level security"):
        with tenant_session(empresas["a"]) as s:
            s.add(Procedimento(empresa_id=empresas["b"], nome="intruso", duracao_avaliacao_min=30))
            s.flush()


def test_tenant_nao_vaza_para_a_proxima_conexao_do_pool(empresas):
    for _ in range(10):  # passa por todas as conexões do pool
        with tenant_session(empresas["a"]):
            pass
    with system_session() as s:
        valor = s.execute(text("SELECT current_setting('app.current_empresa_id', true)")).scalar()
    assert valor in (None, "")


@pytest.mark.parametrize("invalido", [0, -1, "1", None])
def test_tenant_session_recusa_id_invalido(invalido):
    with pytest.raises(ValueError):
        with tenant_session(invalido):
            pass


def test_papel_da_app_aceito_e_superuser_recusado(bancos):
    verificar_papel_seguro(bancos["app"])
    with pytest.raises(PapelInseguroError):
        verificar_papel_seguro(bancos["dono"])


def test_funcao_do_worker_so_devolve_ids(empresas):
    with system_session() as s:
        colunas = s.execute(text("SELECT * FROM clinicas.conversas_pendentes(0)")).keys()
    assert list(colunas) == ["empresa_id", "conversa_id"]


def _engine_de(usuario: str, senha: str):
    from sqlalchemy import create_engine

    from .conftest import DB, _url

    return create_engine(_url(DB, usuario, senha))


def test_dono_direto_de_tabela_recusado(bancos):
    """Caso do servidor: clinicas_owner não é superuser, mas é dono das tabelas."""
    with bancos["dono"].begin() as c:
        c.execute(text("DROP ROLE IF EXISTS teste_dono"))
        c.execute(text("CREATE ROLE teste_dono LOGIN PASSWORD 'x' NOSUPERUSER NOBYPASSRLS"))
        c.execute(text("ALTER TABLE clinicas.resumos_enviados OWNER TO teste_dono"))
    eng = _engine_de("teste_dono", "x")
    try:
        with pytest.raises(PapelInseguroError, match="dono das tabelas"):
            verificar_papel_seguro(eng)
    finally:
        eng.dispose()
        with bancos["dono"].begin() as c:
            c.execute(text("ALTER TABLE clinicas.resumos_enviados OWNER TO postgres"))
            c.execute(text("DROP ROLE teste_dono"))


def test_papel_herdeiro_do_dono_recusado(bancos):
    """Erro de configuração sutil: papel sem atributos especiais, mas membro do dono."""
    dono = bancos["dono"].connect().execute(
        text("SELECT tableowner FROM pg_tables WHERE schemaname = 'clinicas' LIMIT 1")
    ).scalar_one()
    with bancos["dono"].begin() as c:
        c.execute(text("DROP ROLE IF EXISTS teste_herdeiro"))
        c.execute(text(f"CREATE ROLE teste_herdeiro LOGIN PASSWORD 'x' NOSUPERUSER NOBYPASSRLS IN ROLE {dono}"))
    eng = _engine_de("teste_herdeiro", "x")
    try:
        with pytest.raises(PapelInseguroError, match="dono das tabelas"):
            verificar_papel_seguro(eng)
    finally:
        eng.dispose()
        with bancos["dono"].begin() as c:
            c.execute(text("DROP ROLE teste_herdeiro"))


def test_app_nao_altera_nem_apaga_empresas(empresas):
    with system_session() as s:
        assert s.execute(text("SELECT count(*) FROM clinicas.empresas")).scalar_one() == 2
    for sql in ("UPDATE clinicas.empresas SET nome = 'x'", "DELETE FROM clinicas.empresas"):
        with pytest.raises(Exception, match="permission denied"):
            with system_session() as s:
                s.execute(text(sql))
