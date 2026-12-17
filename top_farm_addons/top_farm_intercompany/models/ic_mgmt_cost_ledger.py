from collections import defaultdict

from odoo import api, fields, models

MOVE_TYPES = [
    ('transfer_out', 'Transfer Out'),
    ('transfer_in', 'Transfer In'),
    ('return', 'Return'),
    ('write_off', 'Transit Write-Off'),
    ('external_in', 'Other Receipt'),
    ('consumption', 'Consumption'),
    ('sale', 'Sale'),
    ('customer_return', 'Return From Use or Sale'),
    ('mfg_out', 'Used in Manufacturing'),
    ('mfg_in', 'Manufactured'),
    ('relocation', 'Moved Between Units'),
]


class IcMgmtCostLedger(models.Model):
    """Management subledger: the internal margin embedded in stock that was transferred above its actual cost.

    Odoo owns the actual cost. This ledger only tracks what the management cost adds to it, so the management cost
    of a stock is always the actual cost plus its embedded margin, whatever revaluation Odoo applies.

    The margin sits in a pool per company, business unit and product. It leaves its pool in proportion to the
    quantity that leaves (average cost, like the actual cost):
    - to another pool on a transfer, in transit, or in manufacturing (it follows the materials into the product);
    - to the management P&L of the unit that consumes, sells or loses the goods (`cost_uplift`).

    Every row therefore satisfies, summed over all pools:
        margin_delta = internal_revenue - internal_cost - cost_uplift
    which is why removing the margin still in stock turns the combined management profit into the statutory profit.

    Products that never carried an internal margin have no row: their management cost is their actual cost.

    It has no screen of its own: the divisional management P&L and the Transfer Price columns of the Top Farm reports
    read it.
    """
    _name = 'ic.mgmt.cost.ledger'
    _description = 'Management Cost Ledger'
    _order = 'date desc, id desc'
    _rec_name = 'product_id'

    date = fields.Date(required=True, readonly=True, index=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    unit_id = fields.Many2one('account.analytic.account', string='Business Unit', readonly=True, index=True)
    counterpart_unit_id = fields.Many2one('account.analytic.account', string='Other Business Unit', readonly=True)
    product_id = fields.Many2one('product.product', required=True, readonly=True, index=True)
    product_categ_id = fields.Many2one(related='product_id.categ_id', store=True)
    held_in = fields.Selection(
        [('stock', 'In Stock'), ('transit', 'In Transit'), ('wip', 'In Manufacturing')],
        string='Held', required=True, readonly=True, index=True)
    move_type = fields.Selection(MOVE_TYPES, string='Type', required=True, readonly=True)
    stock_move_id = fields.Many2one('stock.move', readonly=True, index=True, ondelete='restrict')
    transfer_line_id = fields.Many2one(
        'ic.stock.transfer.line', readonly=True, index='btree_not_null', ondelete='restrict')
    transfer_id = fields.Many2one(
        related='transfer_line_id.transfer_id', string='Transfer', store=True, index='btree_not_null')

    qty = fields.Float(string='Quantity', digits='Product Unit', readonly=True)
    actual_value = fields.Monetary(readonly=True, help="At actual cost, as in the statutory stock valuation.")
    margin_delta = fields.Monetary(string='Embedded Margin', readonly=True)
    mgmt_value = fields.Monetary(
        string='Management Value', compute='_compute_mgmt_value', store=True,
        help="At management cost: actual value plus embedded margin.")
    running_mgmt_avg_cost = fields.Float(
        string='Management Average Cost', digits='Product Price', readonly=True, aggregator=None,
        help="Average management cost of the unit's stock right after this move.")

    internal_revenue = fields.Monetary(readonly=True, help="Transfer price earned by the supplying unit.")
    internal_cost = fields.Monetary(
        string='Internal Cost of Sales', readonly=True, help="Management cost of the goods the unit supplied.")
    cost_uplift = fields.Monetary(
        string='Margin Realized', readonly=True,
        help="Internal margin included in the goods the unit consumed, sold or lost: it comes on top of the actual "
             "cost already in its statutory accounts.")

    @api.depends('actual_value', 'margin_delta')
    def _compute_mgmt_value(self):
        for row in self:
            row.mgmt_value = row.actual_value + row.margin_delta

    # -------------------------------------------------------------------------
    # RECORDING
    # -------------------------------------------------------------------------
    @api.model
    def _record_moves(self, moves):
        """Record done stock moves. Called in sudo, right after Odoo has valued them."""
        moves = moves.filtered(lambda m: m.product_id.is_storable and m.quantity_product_uom)
        moves = moves.filtered('ic_role') | self._filter_concerned(moves - moves.filtered('ic_role'))
        if not moves:
            return
        pools = _Pools(self, moves)
        finished = defaultdict(lambda: self.env['stock.move'])
        for move in moves.sorted('id'):
            if move.ic_role:
                self._record_transfer(move, pools)
            elif 'production_id' in move._fields and move.production_id:
                finished[move.production_id] |= move
            else:
                self._record_other(move, pools)
        for production, finished_moves in finished.items():
            self._record_manufactured(production, finished_moves, pools)

    def _filter_concerned(self, moves):
        """Ordinary moves matter only when their product, or the materials of their production, carry a margin."""
        if not moves:
            return moves
        products = {product.id for product, margin in self._read_group(
            [('product_id', 'in', moves.product_id.ids), ('held_in', '=', 'stock')], ['product_id'], ['margin_delta:sum'])}
        concerned = moves.filtered(lambda m: m.product_id.id in products)
        if 'production_id' in moves._fields:
            made = moves.filtered('production_id')
            materials = made.production_id.move_raw_ids
            if materials and self.search_count([('held_in', '=', 'wip'), ('stock_move_id', 'in', materials.ids)], limit=1):
                concerned |= made
        return concerned

    def _add(self, move, held_in, move_type, company, unit, **vals):
        line = move.ic_transfer_line_id
        return self.create({
            'date': fields.Date.context_today(move, move.date),
            'company_id': company.id,
            'unit_id': unit.id,
            'product_id': move.product_id.id,
            'held_in': held_in,
            'move_type': move_type,
            'stock_move_id': move.id,
            'transfer_line_id': line.id,
            **vals,
        })

    # --- Inter-company transfers ----------------------------------------------
    def _record_transfer(self, move, pools):
        line = move.ic_transfer_line_id
        transfer = line.transfer_id
        currency = move.company_currency_id
        source = (transfer.source_company_id, self._get_unit(move.location_id) or transfer.source_unit_id)
        dest = (transfer.dest_company_id, self._get_unit(move.location_dest_id) or transfer.dest_unit_id)
        qty, actual = move.quantity_product_uom, move.ic_posted_value
        role, is_return = move.ic_role, transfer.is_return

        if role in ('dispatch', 'internal'):
            if is_return:
                margin = self._leave_for_return(move, pools, source, dest, qty, actual)
            else:
                price = line.uom_id._compute_price(line.mgmt_unit_price, move.product_id.uom_id)
                revenue = currency.round(price * qty)
                released = pools.release(source, move.product_id, qty)
                pools.add_row(move, source, 'transfer_out', -qty, -actual, -released,
                              counterpart_unit_id=dest[1].id,
                              internal_revenue=revenue, internal_cost=actual + released)
                margin = revenue - actual
            if role == 'internal':
                self._arrive(move, pools, source, dest, qty, actual, margin)
            else:
                self._add(move, 'transit', 'return' if is_return else 'transfer_out', *source,
                          counterpart_unit_id=dest[1].id, qty=qty, actual_value=actual, margin_delta=margin)
            return

        # Out of transit: an exact share of what the dispatch put there
        dispatch = move.ic_dispatch_move_id
        in_transit = self.search([('stock_move_id', '=', dispatch.id), ('held_in', '=', 'transit')], limit=1)
        margin = move._ic_share_of_dispatch(in_transit.margin_delta)
        source = (in_transit.company_id, in_transit.unit_id)
        out = {'qty': -qty, 'actual_value': -actual, 'margin_delta': -margin}
        if role == 'receipt':
            self._add(move, 'transit', 'return' if is_return else 'transfer_in', *source, **out)
            self._arrive(move, pools, source, dest, qty, actual, margin)
        elif role == 'transit_return':
            self._add(move, 'transit', 'return', *source, **out)
            if is_return:
                # The goods being returned never left their unit after all
                pools.add_row(move, source, 'return', qty, actual, margin)
            else:
                sold = self.search([('stock_move_id', '=', dispatch.id), ('held_in', '=', 'stock')], limit=1)
                embedded = move._ic_share_of_dispatch(-sold.margin_delta)
                pools.add_row(move, source, 'return', qty, actual, embedded, counterpart_unit_id=transfer.dest_unit_id.id,
                              internal_revenue=-(actual + margin), internal_cost=-(actual + embedded))
        else:
            self._add(move, 'transit', 'write_off', *source, **out)
            # The loss is borne at the management cost by the side that writes it off
            self._add(move, 'stock', 'write_off', move.company_id, move._ic_get_loss_unit(), cost_uplift=margin)

    def _arrive(self, move, pools, source, dest, qty, actual, margin):
        transfer = move.ic_transfer_line_id.transfer_id
        if not transfer.is_return:
            pools.add_row(move, dest, 'transfer_in', qty, actual, margin, counterpart_unit_id=source[1].id)
            return
        # Back at the supplying unit: its internal sale never happened, on the original basis
        origin = move.ic_transfer_line_id.origin_line_id
        sold = self.search([
            ('transfer_line_id', '=', origin.id), ('move_type', '=', 'transfer_out'), ('held_in', '=', 'stock')])
        sold_qty = -sum(sold.mapped('qty'))
        embedded = -sum(sold.mapped('margin_delta')) * qty / sold_qty if sold_qty else 0
        embedded = move.company_currency_id.round(embedded)
        pools.add_row(move, dest, 'return', qty, actual, embedded, counterpart_unit_id=source[1].id,
                      internal_revenue=-(actual + margin), internal_cost=-(actual + embedded))

    def _leave_for_return(self, move, pools, source, dest, qty, actual):
        """Returned goods take back the margin they brought, not the current average one."""
        origin = move.ic_transfer_line_id.origin_line_id
        received = self.search([
            ('transfer_line_id', '=', origin.id), ('move_type', '=', 'transfer_in'), ('held_in', '=', 'stock')])
        margin = move._ic_share_of_original(sum(received.mapped('margin_delta')))
        pools.add_row(move, source, 'return', -qty, -actual, -margin, counterpart_unit_id=dest[1].id)
        # No stock left: whatever the average kept behind belongs to what was consumed
        leftover = pools.release_if_empty(source, move.product_id)
        if leftover:
            pools.add_row(move, source, 'consumption', 0, 0, -leftover, cost_uplift=leftover)
        return margin

    # --- Every other stock move ------------------------------------------------
    def _record_other(self, move, pools):
        company = move.company_id
        product = move.product_id
        for (source_unit, dest_unit, leaves, enters), qty, actual in self._get_segments(move):
            source, dest = (company, source_unit), (company, dest_unit)
            if leaves and enters:
                if source_unit == dest_unit:
                    continue
                released = pools.release(source, product, qty)
                pools.add_row(move, source, 'relocation', -qty, -actual, -released, counterpart_unit_id=dest_unit.id)
                pools.add_row(move, dest, 'relocation', qty, actual, released, counterpart_unit_id=source_unit.id)
            elif leaves:
                usage = move.location_dest_id.usage
                released = pools.release(source, product, qty, keep=usage == 'supplier')
                if 'raw_material_production_id' in move._fields and move.raw_material_production_id:
                    pools.add_row(move, source, 'mfg_out', -qty, -actual, -released)
                    if released:
                        self._add(move, 'wip', 'mfg_out', *source, qty=qty, actual_value=actual, margin_delta=released)
                else:
                    move_type = 'sale' if usage == 'customer' else 'consumption'
                    pools.add_row(move, source, move_type, -qty, -actual, -released, cost_uplift=released)
            elif enters:
                restored = self._get_restored_margin(move, qty)
                pools.add_row(move, dest, 'customer_return' if restored else 'external_in', qty, actual, restored,
                              cost_uplift=-restored)

    def _get_restored_margin(self, move, qty):
        """Goods coming back from a customer or from consumption bring back the margin they realized."""
        origin = move.origin_returned_move_id
        if not origin or not origin.quantity_product_uom:
            return 0
        realized = sum(self.search([('stock_move_id', '=', origin.id), ('held_in', '=', 'stock')]).mapped('cost_uplift'))
        return move.company_currency_id.round(realized * qty / origin.quantity_product_uom)

    def _record_manufactured(self, production, moves, pools):
        """The margin of the materials follows them into what they made, in proportion to its actual value."""
        held = self._read_group(
            [('held_in', '=', 'wip'), ('stock_move_id', 'in', (production.move_raw_ids | production.move_finished_ids).ids)],
            ['company_id', 'unit_id', 'product_id'], ['margin_delta:sum', 'actual_value:sum', 'qty:sum'])
        currency = production.company_id.currency_id
        total = currency.round(sum(margin for *_key, margin, _actual, _qty in held))
        if not total:
            for move in moves:
                self._record_other(move, pools)
            return
        for company, unit, material, margin, actual, qty in held:
            self._add(moves[0], 'wip', 'mfg_in', company, unit, product_id=material.id,
                      qty=-qty, actual_value=-actual, margin_delta=-margin)
        weights = {move: abs(move.value) for move in moves}
        if not sum(weights.values()):
            weights = {move: move.quantity_product_uom for move in moves}
        whole, done, given = sum(weights.values()), 0, 0
        for move in moves:
            done += weights[move]
            share = currency.round(total * done / whole) - given
            given += share
            unit = self._get_unit(move.location_dest_id)
            pools.add_row(move, (move.company_id, unit), 'mfg_in', move.quantity_product_uom, abs(move.value), share)

    # --- Helpers ---------------------------------------------------------------
    @api.model
    def _get_unit(self, location):
        return location.ic_effective_unit_id if location._ic_is_stock() else self.env['account.analytic.account']

    def _get_segments(self, move):
        """The move split by the business units its lines leave and enter: [(key, quantity, actual value)]."""
        no_unit = self.env['account.analytic.account']
        quantities = defaultdict(float)
        for line in move.move_line_ids:
            source, dest = line.location_id, line.location_dest_id
            leaves, enters = source._ic_is_stock(), dest._ic_is_stock()
            key = (source.ic_effective_unit_id if leaves else no_unit, dest.ic_effective_unit_id if enters else no_unit,
                   leaves, enters)
            quantities[key] += line.quantity_product_uom
        total = sum(quantities.values())
        value = abs(move.value) if move.is_in or move.is_out else (
            move.product_id.with_company(move.company_id).standard_price * total)
        currency = move.company_currency_id
        return [(key, qty, currency.round(value * qty / total)) for key, qty in quantities.items() if qty]


class _Pools:
    """Stock quantity and embedded margin of each pool while a batch of moves is recorded.

    The quantity comes from the actual stock, so opening stock and stock that never passed through the ledger dilute
    the margin as they should. Quants already include the whole batch: its effect is taken out first, then applied
    move by move.
    """

    def __init__(self, ledger, moves):
        self.ledger = ledger
        self.margins = {}
        self.quantities = {}
        self.pending = defaultdict(float)
        for move in moves:
            for line in move.move_line_ids:
                for location, sign in ((line.location_id, -1), (line.location_dest_id, 1)):
                    if location._ic_is_stock():
                        key = (location.company_id, location.ic_effective_unit_id, move.product_id)
                        self.pending[key] += sign * line.quantity_product_uom

    def _load(self, owner, product):
        key = (*owner, product)
        if key not in self.margins:
            company, unit = owner
            [(margin,)] = self.ledger._read_group(
                [('company_id', '=', company.id), ('unit_id', '=', unit.id), ('product_id', '=', product.id),
                 ('held_in', '=', 'stock')], [], ['margin_delta:sum'])
            [(quantity,)] = self.ledger.env['stock.quant']._read_group(
                [('company_id', '=', company.id), ('location_id.ic_effective_unit_id', '=', unit.id),
                 ('product_id', '=', product.id), ('location_id.usage', 'in', ('internal', 'transit'))],
                [], ['quantity:sum'])
            self.margins[key] = company.currency_id.round(margin or 0)
            self.quantities[key] = (quantity or 0) - self.pending[key]
        return key

    def release(self, owner, product, qty, keep=False):
        """Margin leaving the pool with `qty`: its average share, all of it when the stock runs out. With `keep`,
        nothing leaves as long as stock remains (goods sent back to a vendor never carried a margin)."""
        key = self._load(owner, product)
        margin, stock = self.margins[key], self.quantities[key]
        if not margin:
            return 0
        if product.uom_id.compare(qty, stock) >= 0:
            return margin
        return 0 if keep else owner[0].currency_id.round(margin * qty / stock)

    def release_if_empty(self, owner, product):
        key = self._load(owner, product)
        return self.margins[key] if product.uom_id.compare(self.quantities[key], 0) <= 0 else 0

    def add_row(self, move, owner, move_type, qty, actual, margin, **vals):
        company, unit = owner
        product = move.product_id
        key = self._load(owner, product)
        had_margin = bool(self.margins[key])
        self.margins[key] = company.currency_id.round(self.margins[key] + margin)
        self.quantities[key] += qty
        if not (had_margin or margin or move.ic_role):
            return
        cost = product.with_company(company).standard_price
        if product.uom_id.compare(self.quantities[key], 0) > 0:
            cost += self.margins[key] / self.quantities[key]
        self.ledger._add(
            move, 'stock', move_type, company, unit,
            qty=qty, actual_value=actual, margin_delta=margin, running_mgmt_avg_cost=cost, **vals)
