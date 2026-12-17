# -*- coding: utf-8 -*-
import re

from odoo import Command, api, fields, models, _
from odoo.exceptions import UserError
from odoo.tools import SQL, format_date

from .stock_location import BIRD_HOUSE_LEVELS, PLACEMENT_LEVELS
from .stock_lot import FLOCK_END_STAGES


class StockMove(models.Model):
    _inherit = 'stock.move'

    farm_location_id = fields.Many2one(
        'stock.location',
        string='Farm House',
        index='btree_not_null',
        copy=False,
        domain="[('farm_hierarchy_level', 'in', ('brooding', 'broiler_shed', 'cage'))]",
        help="Brooding nursery, broiler shed or cage the move's cost belongs to, set by farm operations (feed log, "
             "egg MO, harvest MO, scrap) for analytic tagging."
    )
    farm_flock_lot_id = fields.Many2one(
        'stock.lot',
        string='Flock Lot',
        index='btree_not_null',
        copy=False,
        domain="[('is_flock_batch', '=', True)]",
        help="On a farm input (feed, medication): the flock it was given to.\n"
             "On chicks dispatched to a brooding nursery or a broiler shed: the flock lot they are placed under."
    )
    farm_lot_conversion = fields.Boolean(
        string='Flock Lot Conversion', readonly=True, copy=False,
        help="Re-labelling move of chicks from their hatchery lot to their flock lot.")

    def _prepare_merge_moves_distinct_fields(self):
        # Feed for two cages (or two flocks) in one picking must stay two moves, or confirming the picking
        # merges them and the whole quantity is charged to the first one.
        return super()._prepare_merge_moves_distinct_fields() + ['farm_location_id', 'farm_flock_lot_id']

    # -------------------------------------------------------------------------
    # ANALYTIC HOOK
    # -------------------------------------------------------------------------
    def _get_analytic_distribution(self):
        """
        The Single Odoo 20 Analytic Hook:
        Charges flock costs to the Flock analytic account (and the Cage account in a cage) across:
        1. Brooding / pre-laying feed & medication pickings to virtual consumption locations.
        2. Raw material feed consumption in egg harvest MOs (mrp.production).
        3. Bird mortality scrap moves.
        4. Nightly unharvested feed fallback write-offs.
        5. Birds leaving the farm (spent hens sold, culls), from one or several houses.
        """
        # Retain any explicit project/higher-priority distribution
        distribution = super()._get_analytic_distribution()
        if distribution or self.farm_lot_conversion:
            return distribution

        # Tag only cost-bearing outgoing moves: finished eggs entering stock must stay untagged
        if not self._is_out():
            return distribution
        flock, house = self._get_farm_flock_and_house()
        if flock:
            return flock.get_flock_analytic_distribution(house)
        if house.farm_analytic_account_id:
            return {str(house.farm_analytic_account_id.id): 100.0}
        if self.product_id.is_farm_bird:
            return self._get_farm_bird_distribution()
        return distribution

    def _get_farm_bird_distribution(self):
        """Birds leaving the farm in one move (e.g. a spent hen delivery picking from several cages): each line
        weighs on the accounts of its flock and of the house it leaves, by quantity."""
        weights = {}
        for line in self.move_line_ids.filtered(lambda ml: ml.lot_id.is_flock_batch):
            house = line.location_id if line.location_id.farm_hierarchy_level in BIRD_HOUSE_LEVELS \
                else self.env['stock.location']
            for key in line.lot_id.get_flock_analytic_distribution(house):
                weights[key] = weights.get(key, 0.0) + line.quantity_product_uom
        total = sum(weights.values())
        if not total:
            return {}
        distribution = {key: round(weight / total * 100.0, 4) for key, weight in weights.items()}
        biggest = max(distribution, key=distribution.get)
        distribution[biggest] = round(distribution[biggest] + 100.0 - sum(distribution.values()), 4)
        return distribution

    def _prepare_analytic_line_values(self, account_field_values, amount, unit_amount):
        values = super()._prepare_analytic_line_values(account_field_values, amount, unit_amount)
        # Core names the line after move.reference, which is empty for a move with no picking,
        # scrap or inventory (e.g. a farm cron write-off); account.analytic.line.name is NOT NULL.
        if not values.get('name'):
            values['name'] = self.product_id.display_name
        return values

    # -------------------------------------------------------------------------
    # VALUATION ENTRY: the flock distribution on the expense line
    # -------------------------------------------------------------------------
    def _get_account_move_line_vals(self):
        """Put the flock distribution on the expense side of the valuation entry (e.g. 510100 Feed Expense):
        posting the entry creates the analytic items on that account, so the Profit and Loss by analytic
        account shows the flock cost, not only its Total column."""
        vals_list = super()._get_account_move_line_vals()
        distribution = self._get_analytic_distribution()
        if distribution:
            counterpart = self._farm_valuation_counterpart_account()
            for vals in vals_list:
                if vals['account_id'] == counterpart.id:
                    vals.update(analytic_distribution=distribution, farm_stock_move_id=self.id,
                                quantity=self._get_valued_qty())
                    break
        return vals_list

    def _farm_valuation_counterpart_account(self):
        """The non-stock side of the valuation entry, as chosen by stock_account (expense, loss or WIP)."""
        return self.location_id.valuation_account_id or self.location_dest_id.valuation_account_id

    def _farm_valuation_analytic_lines(self):
        self.ensure_one()
        return self.account_move_id.line_ids.filtered(lambda line: line.farm_stock_move_id == self).analytic_line_ids

    def _create_analytic_move(self):
        # Posting a stamped valuation entry created the analytic items: they become the move's analytic items
        # (the dashboards read them through the move) and replace the estimate made when the move was picked,
        # instead of a second set from the move itself that would double the cost.
        entry_moves = self.env['stock.move']
        for move in self:
            entry_items = move._farm_valuation_analytic_lines()
            if entry_items:
                (move.analytic_account_line_ids - entry_items).unlink()
                move.analytic_account_line_ids = entry_items
                entry_moves |= move
        return super(StockMove, self - entry_moves)._create_analytic_move()

    @api.model
    def _farm_backfill_valuation_analytics(self):
        """Upgrade to 20.0.2.1.0: stamp the flock distribution on the expense line of the valuation entries
        posted before, then let the entry's analytic items replace the move's own (one set, never two).
        A distribution already set by hand on the entry line is kept."""
        for move in self.search([('state', '=', 'done'), ('account_move_id.state', '=', 'posted')]):
            distribution = move._get_analytic_distribution()
            entry_lines = move.account_move_id.line_ids
            if not distribution or entry_lines.filtered(lambda line: line.farm_stock_move_id == move):
                continue
            line = entry_lines.filtered(
                lambda l: not l.farm_stock_move_id
                and l.account_id == move._farm_valuation_counterpart_account()
                and l.product_id == move.product_id
                and l.name == f'{move.reference} - {move.product_id.name}'
                and move.company_id.currency_id.is_zero(abs(l.balance) - abs(move.value)))[:1]
            if not line:
                continue
            line.with_context(skip_analytic_sync=True).write({
                'farm_stock_move_id': move.id, 'quantity': move._get_valued_qty(),
                'analytic_distribution': line.analytic_distribution or distribution})
            # rebuild the line's analytic items with the quantity (also when the distribution is unchanged)
            line.analytic_line_ids.with_context(skip_analytic_sync=True).unlink()
            line._create_analytic_lines()
            move._create_analytic_move()

    def _get_farm_flock_and_house(self):
        """Return the flock lot and the brooding nursery or cage whose analytic accounts carry this move's
        cost (either may be empty)."""
        self.ensure_one()
        # Case A: Explicit references stamped on the move (feed log, medication, mortality scrap)
        if self.farm_flock_lot_id or self.farm_location_id:
            return self.farm_flock_lot_id, self.farm_location_id

        # Case B: Raw component of an Egg Collection MO. mrp.production and its farm_collection_id
        # come from mrp / top_farm_operations, which this module does not depend on.
        production = self['raw_material_production_id'] if 'raw_material_production_id' in self._fields else False
        if production and 'farm_collection_id' in production._fields and production.farm_collection_id:
            collection = production.farm_collection_id
            return collection.flock_lot_id, collection.cage_location_id
        return self.env['stock.lot'], self.env['stock.location']

    # -------------------------------------------------------------------------
    # FLOCK LOTS: hatchery arrival and placement in a brooding nursery
    # -------------------------------------------------------------------------
    def _action_done(self, cancel_backorder=False):
        self._farm_check_flock_lot_entry()
        self._farm_check_house_occupancy()
        moves = super()._action_done(cancel_backorder=cancel_backorder)
        moves._farm_stamp_arrival_date()
        moves._farm_place_flocks()
        return moves

    def _farm_brooding_placement_lines(self):
        """Lines of bird moves bringing a hatchery (non-flock) lot into a brooding nursery or a broiler shed."""
        return self.filtered(lambda m: m.product_id.is_farm_bird and not m.farm_lot_conversion).move_line_ids.filtered(
            lambda ml: ml.location_dest_id.farm_hierarchy_level in PLACEMENT_LEVELS and not ml.lot_id.is_flock_batch)

    def _farm_check_flock_lot_entry(self):
        """Approach A: the clerk must enter the flock lot before chicks reach a brooding nursery. Layer chicks are
        placed in brooding nurseries (then allocated to cages), broiler chicks in the broiler shed they grow in."""
        for line in self._farm_brooding_placement_lines():
            move = line.move_id
            house = line.location_dest_id
            broiler = move.product_id.farm_flock_type == 'broiler'
            if broiler != (house.farm_hierarchy_level == 'broiler_shed'):
                raise UserError(_(
                    "%(product)s cannot be placed in %(house)s: broiler chicks go to a Broiler Shed, layer chicks to "
                    "a Brooding Nursery.", product=move.product_id.display_name, house=house.display_name))
            flock = move.farm_flock_lot_id
            if flock and flock.product_id != move.product_id:
                raise UserError(_("The flock lot %(lot)s is a lot of %(lot_product)s, not of %(product)s.",
                                  lot=flock.name, lot_product=flock.product_id.display_name,
                                  product=move.product_id.display_name))
            if not flock and move.company_id.farm_lot_generation_mode == 'manual':
                raise UserError(_(
                    "Enter the Flock Lot of the %(product)s dispatched to %(location)s before validating "
                    "(Flock Lot column of the transfer, e.g. %(example)s).",
                    product=move.product_id.display_name, location=line.location_dest_id.display_name,
                    example=move._farm_flock_lot_name(line.location_dest_id, line.lot_id)))

    # -------------------------------------------------------------------------
    # HOUSE OCCUPANCY: one batch per brooding nursery, broiler shed or cage
    # -------------------------------------------------------------------------
    def _farm_check_house_occupancy(self):
        """Every move bringing birds into a house (dispatch, cage allocation, internal transfer, receipt, return,
        inventory adjustment, mortality reversal) passes here: the house must be free for their batch, and all the
        birds entering it together must be of one batch."""
        incoming = {}
        for move in self.filtered(lambda m: m.product_id.is_farm_bird and not m.farm_lot_conversion and m.picked
                                  and m.state not in ('done', 'cancel')):
            for line in move.move_line_ids.filtered(lambda ml: ml.picked and ml.quantity_product_uom > 0):
                house = line.location_dest_id._farm_get_houses()
                if not house or house == line.location_id._farm_get_houses():
                    continue
                move._farm_check_birds_can_enter(line, house)
                flock, new_batch = move._farm_get_incoming_batch(line, house)
                incoming.setdefault(house, {})[flock.id or new_batch] = (flock, new_batch)
        if not incoming:
            return
        # Two transfers validated at the same time do not see each other's birds. Touching the houses makes the
        # second one wait, then fail on a concurrent update, so that Odoo runs it again on the final stock (a
        # SELECT FOR UPDATE would let it go on with the stock it read before).
        self.env.cr.execute(SQL(
            "UPDATE stock_location SET write_date = write_date WHERE id IN %s",
            tuple(sorted(house.id for house in incoming))))
        for house, batches in incoming.items():
            if len(batches) > 1:
                raise UserError(_(
                    "This operation brings several batches into %(house)s: %(batches)s. A house holds one batch at a "
                    "time: send each batch to its own house.", house=house.display_name,
                    batches=", ".join(flock.name or new_batch for flock, new_batch in batches.values())))
            [(flock, new_batch)] = batches.values()
            house._farm_check_available_for_batch(flock, new_batch, moves=self)

    def _farm_check_birds_can_enter(self, line, house):
        """Rules on the birds themselves, whatever the house holds."""
        self.ensure_one()
        lot = line.lot_id
        stages = dict(lot._fields['flock_stage']._description_selection(self.env))
        if lot.is_flock_batch:
            if lot.flock_stage in FLOCK_END_STAGES and not self._farm_corrects_ended_flock(lot):
                raise UserError(_(
                    "%(flock)s is %(stage)s: its birds cannot be moved into %(house)s.",
                    flock=lot.name, stage=stages[lot.flock_stage], house=house.display_name))
            return
        if house.farm_hierarchy_level == 'cage':
            raise UserError(_(
                "%(lot)s is not a flock: day-old chicks cannot be placed directly in %(house)s. Dispatch them to a "
                "Brooding Nursery, then use Allocate to Cages.",
                lot=lot.name or line.lot_name or self.product_id.display_name, house=house.display_name))
        flock = self.farm_flock_lot_id
        if flock.flock_stage and flock.flock_stage != 'brooding':
            raise UserError(_(
                "Day-old chicks cannot join %(flock)s: it is %(stage)s. Chicks are only added to a batch that is "
                "still Brooding. Enter a new flock lot.", flock=flock.name, stage=stages[flock.flock_stage]))

    def _farm_corrects_ended_flock(self, flock):
        """True when the move only puts back birds that never really left a spent or closed flock."""
        return False

    def _farm_get_incoming_batch(self, line, house):
        """(flock, name of a new flock): the batch the birds of `line` belong to once they are in `house`. The
        flock is empty when its lot is only created on validation (Approach B); both are empty when the clerk has
        still to enter it (Approach A)."""
        self.ensure_one()
        if line.lot_id.is_flock_batch:
            return line.lot_id, False
        if self.farm_flock_lot_id:
            return self.farm_flock_lot_id, False
        if self.company_id.farm_lot_generation_mode == 'manual' or house.farm_hierarchy_level not in PLACEMENT_LEVELS:
            return self.env['stock.lot'], False
        if self.product_id.farm_flock_type == 'broiler':
            arrival = self._farm_broiler_arrival_date(line.lot_id)
            batch = self._farm_find_broiler_batch(house, arrival)
            name = _("a new broiler batch (chicks of %s)", format_date(self.env, arrival))
        else:
            batch, name = self._farm_find_layer_flock(house, line.lot_id)
        return batch, not batch and name

    def _farm_get_open_batches(self, houses):
        """[(house, flock, name of a new flock)]: the batches this open move holds or plans in `houses`."""
        self.ensure_one()
        if not self.product_id.is_farm_bird:
            # feed or medication still to be given to a flock
            batches = [(houses & self.farm_location_id, self.farm_flock_lot_id, False)]
        elif self.move_line_ids:
            batches = []
            for line in self.move_line_ids:
                source = houses._farm_house_containing(line.location_id)
                destination = houses._farm_house_containing(line.location_dest_id)
                if source and line.lot_id.is_flock_batch:
                    batches.append((source, line.lot_id, False))
                if destination:
                    batches.append((destination, *self._farm_get_incoming_batch(line, destination)))
        else:
            batches = [(houses._farm_house_containing(location), self.farm_flock_lot_id, False)
                       for location in self.location_id | self.location_dest_id]
        return [(house, flock, name) for house, flock, name in batches if house and (flock or name)]

    def _farm_stamp_arrival_date(self):
        """A chick receipt from the hatchery dates its lot: the flock age counts from that day."""
        for move in self.filtered(lambda m: m.state == 'done' and m.product_id.is_farm_bird
                                  and m.location_id.usage == 'supplier'):
            arrival = fields.Date.context_today(move, move.date)
            move.move_line_ids.lot_id.filtered(lambda lot: not lot.farm_arrival_date).farm_arrival_date = arrival

    def _farm_place_flocks(self):
        """Odoo moves a lot unchanged from source to destination, so chicks reach the brooding nursery under
        their hatchery lot. Re-label them there as their flock lot: the one entered on the move (Approach A)
        or the generated estate lot (Approach B)."""
        conversion = self.env.ref('top_farm_core.location_flock_lot_conversion')
        lines = self.filtered(lambda m: m.state == 'done')._farm_brooding_placement_lines().filtered('lot_id')
        placed = {}
        for (move, brooding, source_lot), group in lines.grouped(
                lambda ml: (ml.move_id, ml.location_dest_id, ml.lot_id)).items():
            flock = move.farm_flock_lot_id or move._farm_generate_flock_lot(brooding, source_lot)
            move._farm_relot(brooding, source_lot, flock, sum(group.mapped('quantity_product_uom')), conversion)
            placed[move] = placed.get(move, flock.browse()) | flock
        # show the generated flock lot on the transfer line (Approach B), when the line made only one
        for move, flocks in placed.items():
            if not move.farm_flock_lot_id and len(flocks) == 1:
                move.farm_flock_lot_id = flocks

    def _farm_flock_lot_name(self, brooding, source_lot):
        """[Estate Code]-[DD-MM-YYYY], dated by the chick arrival or the transfer as the settings say.
        A broiler batch takes the next number of the broiler batch sequence (BR-BATCH-2026-001)."""
        self.ensure_one()
        if self.product_id.farm_flock_type == 'broiler':
            sequence = self.env['ir.sequence'].sudo().search([('code', '=', 'farm.broiler.batch')], limit=1)
            return sequence.get_next_char(sequence.number_next_actual) if sequence else 'BR-BATCH'
        farm = brooding.parent_farm_location_id
        code = re.sub(r'[^A-Za-z0-9]+', '-', farm.farm_code or farm.name).strip('-').upper()
        lot_date = fields.Date.context_today(self, self.date)
        if self.company_id.farm_lot_date_source == 'arrival' and source_lot.farm_arrival_date:
            lot_date = source_lot.farm_arrival_date
        return f"{code}-{lot_date.strftime('%d-%m-%Y')}"

    def _farm_find_layer_flock(self, brooding, source_lot):
        """(existing lot or empty, name) of the flock lot Approach B places the chicks under. A flock of that name
        still in brooding is reused: more chicks of the same arrival join it. A flock of that name that has already
        left brooding is another flock: the new one gets a suffix."""
        self.ensure_one()
        base = self._farm_flock_lot_name(brooding, source_lot)
        name, suffix = base, 1
        while True:
            lot = self.env['stock.lot'].search([
                ('product_id', '=', self.product_id.id), ('name', '=', name),
                ('company_id', 'in', [self.company_id.id, False])], limit=1)
            if not lot or not lot.is_flock_batch or lot.flock_stage == 'brooding':
                return lot, name
            suffix += 1
            name = f"{base}-{suffix}"

    def _farm_generate_flock_lot(self, brooding, source_lot):
        """Approach B: the flock found under the estate name, or a new one."""
        self.ensure_one()
        if self.product_id.farm_flock_type == 'broiler':
            return self._farm_generate_broiler_batch(brooding, source_lot)
        flock, name = self._farm_find_layer_flock(brooding, source_lot)
        if flock and not flock.is_flock_batch:
            raise UserError(_("The lot %s already exists and is not a flock. Rename it, or enter the flock "
                              "lot on the transfer.", name))
        return flock or self.env['stock.lot'].create({
            'name': name,
            'product_id': self.product_id.id,
            'company_id': self.company_id.id,
            'is_flock_batch': True,
            'farm_location_id': brooding.parent_farm_location_id.id,
        })

    def _farm_broiler_arrival_date(self, source_lot):
        return source_lot.farm_arrival_date or fields.Date.context_today(self, self.date)

    def _farm_find_broiler_batch(self, shed, arrival):
        """A shed is filled all-in: chicks of the same arrival as the batch still Brooding in it are part of it."""
        return shed._get_flock_lots().filtered(
            lambda lot: lot.product_id == self.product_id and lot.flock_stage == 'brooding'
            and lot.farm_arrival_date == arrival)[:1]

    def _farm_generate_broiler_batch(self, shed, source_lot):
        """Approach B for broilers: the batch of the same arrival still Brooding in the shed, otherwise a new batch
        numbered from the broiler batch sequence."""
        self.ensure_one()
        batch = self._farm_find_broiler_batch(shed, self._farm_broiler_arrival_date(source_lot))
        if batch:
            return batch
        name = self.env['ir.sequence'].with_company(self.company_id).next_by_code('farm.broiler.batch')
        if not name:
            raise UserError(_("The broiler batch sequence (code farm.broiler.batch) is missing."))
        return self.env['stock.lot'].create({
            'name': name,
            'product_id': self.product_id.id,
            'company_id': self.company_id.id,
            'is_flock_batch': True,
            'farm_location_id': shed.parent_farm_location_id.id,
        })

    def _farm_relot(self, brooding, source_lot, flock, qty, conversion):
        """Re-label `qty` birds of `source_lot` in `brooding` as `flock`: out to the conversion location under
        the hatchery lot, back in under the flock lot. The outgoing move is valued first so the flock lot
        receives the exact cost of `source_lot` (not product average cost), and the conversion location having
        no account, no journal entry is posted."""
        self.ensure_one()
        product = self.product_id
        label = _("Flock lot %(flock)s from %(lot)s", flock=flock.name, lot=source_lot.name)
        out_price = (source_lot.standard_price if product.lot_valuated and source_lot.standard_price
                     else (self.price_unit or product.standard_price))

        def _make_move(source, destination, lot, price_unit):
            return self.create({
                'product_id': product.id,
                'uom_id': product.uom_id.id,
                'product_uom_qty': qty,
                'price_unit': price_unit,
                'location_id': source.id,
                'location_dest_id': destination.id,
                'company_id': self.company_id.id,
                'origin': self.reference,
                # a move with no picking has an empty reference unless it is an inventory move
                'is_inventory': True,
                'inventory_name': label,
                'farm_lot_conversion': True,
                'picked': True,
                'move_line_ids': [Command.create({
                    'product_id': product.id,
                    'uom_id': product.uom_id.id,
                    'quantity': qty,
                    'location_id': source.id,
                    'location_dest_id': destination.id,
                    'lot_id': lot.id,
                    'picked': True,
                })],
            })

        out_move = _make_move(brooding, conversion, source_lot, out_price)
        out_move._action_done()
        if out_move.state != 'done':
            raise UserError(_("The chicks of lot %s could not be re-labelled as their flock lot.", source_lot.name))

        incoming_cost = abs(out_move.value) if out_move.value else (abs(self.value) if self.value else (out_price * qty))
        unit_cost = incoming_cost / qty if qty else out_price
        if product.lot_valuated and qty:
            # Odoo 20 reads lot.standard_price for incoming lot-valuated inventory moves
            flock_sudo = flock.sudo().with_company(self.company_id)
            total_qty = flock.initial_bird_count + qty
            new_unit = (flock.chick_cost + incoming_cost) / total_qty if flock.initial_bird_count and total_qty else unit_cost
            flock_sudo.with_context(disable_auto_revaluation=True).standard_price = new_unit

        in_move = _make_move(conversion, brooding, flock, unit_cost)
        in_move._action_done()
        if in_move.state != 'done':
            raise UserError(_("The chicks of lot %s could not be re-labelled as their flock lot.", source_lot.name))
        if not in_move.value and incoming_cost:
            in_move.value = incoming_cost
            if hasattr(in_move, 'remaining_value') and in_move.remaining_value:
                in_move.remaining_value = incoming_cost
        chick_cost = in_move.value or incoming_cost
        values = {
            'is_flock_batch': True,
            'initial_bird_count': flock.initial_bird_count + round(qty),
            'chick_cost': flock.chick_cost + chick_cost,
            'farm_location_id': flock.farm_location_id.id or brooding.parent_farm_location_id.id,
            'farm_arrival_date': (flock.farm_arrival_date or source_lot.farm_arrival_date
                                  or fields.Date.context_today(self, self.date)),
            'farm_source_lot_id': flock.farm_source_lot_id.id or source_lot.id,
        }
        flock.write(values)
        flock.message_post(body=_(
            "%(qty)s chicks placed in %(brooding)s from hatchery lot %(lot)s (%(reference)s).",
            qty=f"{qty:g}", brooding=brooding.display_name, lot=source_lot.name, reference=self.reference),
            subtype_xmlid='mail.mt_note')
