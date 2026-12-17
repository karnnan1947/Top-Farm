from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import FarmCommon


@tagged('post_install', '-at_install')
class TestStageCorrections(FarmCommon):

    def _count_documents(self):
        return [self.env[model].sudo().search_count([]) for model in (
            'account.move', 'account.move.line', 'account.analytic.line', 'stock.move')]

    def test_mark_spent_posts_nothing_and_holds_cage(self):
        """Mark as Spent stops the batch with zero accounting/stock entries; cages stay occupied until cleared."""
        flock = self._place_layers_in_cages("Flock 1", self.cage_1, self.cage_2)
        before = self._count_documents()
        flock.with_user(self.manager_user).action_mark_spent()
        self.assertEqual(self._count_documents(), before)
        self.assertEqual(flock.flock_stage, 'spent')
        self.assertTrue(flock.depletion_date)
        self._assertStatus(self.cage_1, 'occupied', "100 live birds of Flock 1 (Spent / Depleted)")

    def test_rollbacks_are_for_administrators(self):
        flock = self._place_layers_in_cages("Flock 1", self.cage_1)
        batch = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        batch.action_start_broiler_growing()
        with self.assertRaises(AccessError):
            flock.with_user(self.manager_user).action_back_to_rearing()
        with self.assertRaises(AccessError):
            batch.with_user(self.manager_user).action_back_to_brooding()
        flock.with_user(self.admin_user).action_back_to_rearing()
        batch.with_user(self.admin_user).action_back_to_brooding()
        self.assertEqual((flock.flock_stage, batch.flock_stage), ('rearing', 'brooding'))

    def test_buttons(self):
        def buttons(user):
            arch = self.env['stock.lot'].with_user(user).get_view(
                self.env.ref('stock.view_production_lot_form').id, 'form')['arch']
            return {name for name in ('action_back_to_rearing', 'action_back_to_brooding',
                                      'action_mark_spent', 'action_close_broiler_batch') if f'name="{name}"' in arch}
        everyone = {'action_mark_spent', 'action_close_broiler_batch'}
        self.assertEqual(buttons(self.manager_user), everyone)
        self.assertEqual(buttons(self.admin_user), everyone | {'action_back_to_rearing', 'action_back_to_brooding'})
