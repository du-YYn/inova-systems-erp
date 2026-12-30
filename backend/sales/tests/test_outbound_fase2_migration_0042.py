"""A migração 0042 só acrescenta estrutura. Não apaga nem reescreve prospects."""
from importlib import import_module


def test_migration_0042_is_additive():
    module = import_module('sales.migrations.0042_outbound_fase2_ia_conectores')
    migration = module.Migration
    names = [op.__class__.__name__ for op in migration.operations]
    assert 'DeleteModel' not in names
    assert 'RemoveField' not in names
    assert 'RunPython' not in names
    assert 'RunSQL' not in names
    assert 'RenameField' not in names
    assert set(names) <= {'CreateModel', 'AddField', 'AlterField', 'AddConstraint', 'AddIndex'}
    altered = [op for op in migration.operations if op.__class__.__name__ == 'AlterField']
    assert len(altered) == 1
    assert altered[0].model_name == 'outboundinteractionlog'
    assert altered[0].name == 'status'
    assert ('sales', '0041_outbound_fase2') in migration.dependencies
