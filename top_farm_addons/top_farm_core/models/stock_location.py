# -*- coding: utf-8 -*-
from collections import defaultdict

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import float_compare

from .stock_lot import BROILER_LIVE_STAGES

# Bird houses: the locations live birds are kept in. Laying sheds only group cages.
BIRD_HOUSE_LEVELS = ('brooding', 'broiler_shed', 'cage')
# Houses day-old chicks are placed in, where their flock lot is created
PLACEMENT_LEVELS = ('brooding', 'broiler_shed')
# Stock moves that are planned or reserved but not done yet
OPEN_MOVE_STATES = ('waiting', 'confirmed', 'partially_available', 'assigned')


class StockLocation(models.Model):
    _inherit = 'stock.location'

    farm_hierarchy_level = fields.Selection([
        ('farm', 'Farm Facility'),
        ('brooding', 'Brooding Nursery'),
        ('shed', 'Laying Shed'),
        ('cage', 'Cage'),
        ('broiler_shed', 'Broiler Shed'),
    ], string='Farm Hierarchy Level', index=True,
       help="Permanent farm infrastructure. Farm Facility: an estate. Brooding Nursery: heated house where "
            "day-old chicks spend their first weeks. Laying Shed: groups cages. Cage: where pullets and hens "
            "live from the cage allocation on. Broiler Shed: house a broiler batch lives in from placement to "
            "harvest. Flocks are lots that move through these locations.")

    farm_code = fields.Char(
        string='Estate Code',
        help="Short code of the farm estate (e.g. IHL), used to name its flock lots (IHL-19-10-2026).")

    parent_farm_location_id = fields.Many2one(
        'stock.location',
        string='Farm',
        compute='_compute_parent_farm_location',
        store=True,
        recursive=True,
        index=True,
        help="Automatically resolved farm facility above a brooding nursery, shed or cage (a farm is its own farm)."
    )

    farm_analytic_account_id = fields.Many2one(
        'account.analytic.account',
        string='Cage Analytic Account',
        copy=False,
        check_company=True,
        help="Analytic account of the cage. Cage costs are tagged to it together with the flock's own account, "
             "so it must belong to another root plan than the Flock Analytic Plan."
    )

    live_bird_count = fields.Integer(
        string='Live Birds',
        compute='_compute_live_bird_count',
        help="Current count of live birds on hand at this location and its sublocations (from stock.quant)."
    )

    sub_cage_count = fields.Integer(
        string='Cages Count',
        compute='_compute_sub_cage_count',
        help="Number of cages under this farm or shed."
    )

    flock_lot_ids = fields.Many2many(
        'stock.lot', string='Flocks Present', compute='_compute_flock_lot_ids',
        help="Flock lots with live birds in this location (and its sublocations) now.")

    # One batch per house: a brooding nursery, broiler shed or cage takes a new batch only once it is Available
    farm_house_status = fields.Selection([
        ('available', 'Available'),
        ('occupied', 'Occupied'),
        ('cleanup_required', 'Cleanup Required'),
    ], string='House Status', compute='_compute_farm_house_status', compute_sudo=True,
        help="Available: no bird and nothing pending, a new batch can be placed.\n"
             "Occupied: live birds are in the house; no other batch can enter.\n"
             "Cleanup Required: no bird is left, but something is still open in the house (a transfer, a log, or a "
             "broiler batch not closed yet).")
    farm_current_flock_id = fields.Many2one(
        'stock.lot', string='Current Batch', compute='_compute_farm_house_status', compute_sudo=True,
        help="Flock or batch living in the house now.")
    farm_house_block_reason = fields.Text(
        string='Not Available Because', compute='_compute_farm_house_status', compute_sudo=True)

    farm_broiler_cost_pool = fields.Boolean(
        string='Broiler Cost Pool',
        help="Virtual location receiving the feed, medication and dead birds of broiler batches. Their cost stays "
             "capitalized in the batch until a harvest releases it into the meat: give the location a current "
             "asset valuation account (e.g. Biological Assets - Broiler Rearing Costs), not an expense.")

    # -------------------------------------------------------------------------
    # COMPUTE METHODS
    # -------------------------------------------------------------------------
    @api.depends('farm_hierarchy_level', 'location_id.parent_farm_location_id')
    def _compute_parent_farm_location(self):
        """A farm is its own farm; everything below it inherits the nearest farm above, so moving a shed
        to another farm re-resolves it and all of its cages. Locations outside a farm have none."""
        for loc in self:
            if loc.farm_hierarchy_level == 'farm':
                loc.parent_farm_location_id = loc
            else:
                loc.parent_farm_location_id = loc.location_id.parent_farm_location_id

    def _compute_live_bird_count(self):
        counts = self._origin._get_live_bird_counts()
        for loc in self:
            loc.live_bird_count = counts.get(loc._origin.id, 0)

    def _compute_sub_cage_count(self):
        """Count the cages under this farm or shed."""
        for loc in self:
            if loc.farm_hierarchy_level in ('farm', 'shed') and loc._origin.id:
                loc.sub_cage_count = self.search_count([
                    ('id', 'child_of', loc._origin.id),
                    ('farm_hierarchy_level', '=', 'cage'),
                ])
            else:
                loc.sub_cage_count = 0

    def _compute_flock_lot_ids(self):
        for loc in self:
            loc.flock_lot_ids = loc._origin._get_flock_lots() if loc._origin.id else False

    def _compute_farm_house_status(self):
        houses = self._origin.filtered(lambda loc: loc.id and loc.farm_hierarchy_level in BIRD_HOUSE_LEVELS)
        birds = houses._farm_get_birds_by_lot()
        blockers = houses.filtered(lambda house: not birds[house.id])._farm_get_blockers()
        for loc in self:
            status, flock, reason = False, self.env['stock.lot'], False
            house_id = loc._origin.id
            if birds.get(house_id):
                status = 'occupied'
                flock = max(birds[house_id], key=birds[house_id].get)
                reason = self._farm_describe_birds(birds[house_id])
            elif blockers.get(house_id):
                status = 'cleanup_required'
                reason = "\n".join(blockers[house_id])
            elif house_id in birds:
                status = 'available'
            loc.farm_house_status = status
            loc.farm_current_flock_id = flock if flock.is_flock_batch else False
            loc.farm_house_block_reason = reason

    # -------------------------------------------------------------------------
    # CONSTRAINTS
    # -------------------------------------------------------------------------
    @api.constrains('farm_hierarchy_level', 'parent_farm_location_id')
    def _check_inside_farm(self):
        """Brooding nurseries, sheds and cages belong to an estate: its code names the flock lots."""
        for loc in self:
            if loc.farm_hierarchy_level not in (False, 'farm') and not loc.parent_farm_location_id:
                raise ValidationError(_(
                    "'%(location)s' must be located under a location classified as 'Farm Facility'.",
                    location=loc.display_name))

    @api.constrains('farm_code', 'farm_hierarchy_level', 'company_id')
    def _check_farm_code(self):
        for loc in self.filtered(lambda l: l.farm_hierarchy_level == 'farm' and l.farm_code):
            if self.search_count([('id', '!=', loc.id), ('farm_hierarchy_level', '=', 'farm'),
                                  ('farm_code', '=ilike', loc.farm_code), ('company_id', '=', loc.company_id.id)]):
                raise ValidationError(_("Another farm already uses the estate code %s.", loc.farm_code))

    @api.constrains('farm_analytic_account_id')
    def _check_cage_analytic_plan(self):
        """A cage's cost lands on ONE analytic line holding both the flock account and the cage account, one
        column per root plan. Two accounts of the same root plan would share a column and one of them would be
        silently dropped, so a cage account must not come from a plan used by flock accounts."""
        for loc in self.filtered('farm_analytic_account_id'):
            plan = loc.farm_analytic_account_id.root_plan_id
            company = loc.company_id or self.env.company
            if plan == company._get_farm_flock_plan().root_id or self.env['stock.lot'].search_count(
                    [('flock_analytic_account_id.root_plan_id', '=', plan.id)], limit=1):
                raise ValidationError(_(
                    "The analytic account of %(cage)s belongs to the plan '%(plan)s', which holds flock accounts. "
                    "Use an account of another root plan for cages (e.g. Farm Cages).",
                    cage=loc.display_name, plan=plan.display_name))

    # -------------------------------------------------------------------------
    # PUBLIC HELPER METHODS
    # -------------------------------------------------------------------------
    def _get_live_bird_counts(self, lot=None):
        """Return {location id: live birds on hand in it and all its sublocations}, in one query.
        With `lot`, only the birds of that flock."""
        locations = self.filtered('id')
        if not locations:
            return {}
        domain = [('location_id', 'child_of', locations.ids), ('product_id.is_farm_bird', '=', True)]
        if lot is not None:
            domain.append(('lot_id', '=', lot.id))
        groups = self.env['stock.quant']._read_group(domain, groupby=['location_id'], aggregates=['quantity:sum'])
        counts = dict.fromkeys(locations.ids, 0.0)
        for quant_location, quantity in groups:
            # parent_path ('1/7/42/57/') lists the quant's location and every ancestor of it
            for ancestor_id in quant_location.parent_path.split('/')[:-1]:
                if int(ancestor_id) in counts:
                    counts[int(ancestor_id)] += quantity
        return {location_id: round(quantity) for location_id, quantity in counts.items()}

    def get_live_bird_count(self, lot=None):
        """Query live bird count on hand for single record operations (always read fresh)."""
        self.ensure_one()
        return self._get_live_bird_counts(lot).get(self.id, 0)

    def _get_flock_lots(self):
        """Flock lots with live birds in this location and its sublocations."""
        self.ensure_one()
        quants = self.env['stock.quant'].search([
            ('location_id', 'child_of', self.id), ('product_id.is_farm_bird', '=', True),
            ('quantity', '>', 0), ('lot_id.is_flock_batch', '=', True)])
        return quants.lot_id

    # -------------------------------------------------------------------------
    # HOUSE OCCUPANCY: one batch per brooding nursery, broiler shed or cage
    # -------------------------------------------------------------------------
    def _farm_get_houses(self):
        """The bird houses these locations are, or are inside of (nothing for a location outside the houses)."""
        houses = self.browse()
        for location in self:
            while location and location.farm_hierarchy_level not in BIRD_HOUSE_LEVELS:
                location = location.location_id
            houses |= location
        return houses

    def _farm_house_containing(self, location):
        """The house of `self` that is `location` or contains it."""
        ids = set(self.ids)
        for location_id in reversed((location.parent_path or '').split('/')[:-1]):
            if int(location_id) in ids:
                return self.browse(int(location_id))
        return self.browse()

    def _farm_get_birds_by_lot(self):
        """{house id: {lot: live birds}} of the birds on hand in each house, whatever their lot: chicks still under
        their hatchery lot occupy the house too."""
        birds = {house.id: defaultdict(float) for house in self}
        if self:
            for location, lot, quantity in self.env['stock.quant'].sudo()._read_group(
                    [('location_id', 'child_of', self.ids), ('product_id.is_farm_bird', '=', True)],
                    ['location_id', 'lot_id'], ['quantity:sum']):
                birds[self._farm_house_containing(location).id][lot] += quantity
        return {house_id: {lot: quantity for lot, quantity in lots.items()
                           if float_compare(quantity, 0.0, precision_digits=2) > 0}
                for house_id, lots in birds.items()}

    @api.model
    def _farm_describe_birds(self, birds):
        """'120 live birds of X (Spent / Depleted), 50 live birds of Y (Laying)'"""
        stages = dict(self.env['stock.lot']._fields['flock_stage']._description_selection(self.env))
        parts = []
        for lot, quantity in birds.items():
            values = {'birds': f"{quantity:,.0f}", 'flock': lot.name or _("no lot")}
            if lot.flock_stage:
                parts.append(_("%(birds)s live birds of %(flock)s (%(stage)s)", stage=stages[lot.flock_stage], **values))
            else:
                parts.append(_("%(birds)s live birds of %(flock)s", **values))
        return ", ".join(parts)

    def _farm_get_pending_house_blockers(self, flock):
        """{house id: [reason]}: documents of a batch other than `flock` (of any batch when it is empty) that are
        still open in each house, even when its last bird is gone. Extended by the modules that own the documents
        (feed logs, egg collections, mortality logs).

        Here, a broiler batch that lost its last bird without being closed: its Broiler Cost Pool is not settled
        yet. A batch still alive in another shed cannot be closed, so it does not hold the shed it has left."""
        blockers = defaultdict(list)
        sheds = self.filtered(lambda house: house.farm_hierarchy_level == 'broiler_shed')
        if not sheds:
            return blockers
        batches = self.env['stock.lot'].sudo().search([
            ('is_flock_batch', '=', True), ('flock_type', '=', 'broiler'),
            ('flock_stage', 'in', BROILER_LIVE_STAGES), ('id', '!=', flock.id)])
        live = batches._get_live_bird_counts()
        batches = batches.filtered(lambda batch: not live.get(batch.id))
        if batches:
            for location, batch in self.env['stock.move.line'].sudo()._read_group(
                    [('state', '=', 'done'), ('lot_id', 'in', batches.ids),
                     ('location_dest_id', 'child_of', sheds.ids)],
                    ['location_dest_id', 'lot_id']):
                shed = sheds._farm_house_containing(location)
                reason = _("Broiler batch %s has no live bird left but is not closed: use Close Batch on it.",
                           batch.name)
                if reason not in blockers[shed.id]:
                    blockers[shed.id].append(reason)
        return blockers

    def _farm_get_open_move_blockers(self, flock, new_batch, moves):
        """{house id: [reason]}: stock moves of another batch planned or reserved in each house, except `moves`, the
        ones being validated. A move whose batch is not known yet is left out: it is checked when it is validated."""
        blockers = defaultdict(list)
        if not self:
            return blockers
        open_moves = self.env['stock.move'].sudo().search([
            ('state', 'in', OPEN_MOVE_STATES), ('id', 'not in', moves.ids), ('farm_lot_conversion', '=', False),
            '|', ('farm_location_id', 'in', self.ids),
            '&', ('product_id.is_farm_bird', '=', True),
            '|', '|', '|', ('location_id', 'child_of', self.ids), ('location_dest_id', 'child_of', self.ids),
            ('move_line_ids.location_id', 'child_of', self.ids),
            ('move_line_ids.location_dest_id', 'child_of', self.ids)])
        for move in open_moves:
            for house, batch, name in move._farm_get_open_batches(self):
                if (batch.id or name) != (flock.id or new_batch):
                    reason = _("Transfer %(transfer)s of %(batch)s is still open: validate or cancel it.",
                               transfer=move.reference or move.origin or move.product_id.display_name,
                               batch=batch.name or name)
                    if reason not in blockers[house.id]:
                        blockers[house.id].append(reason)
        return blockers

    def _farm_get_blockers(self, flock=None, new_batch=False, moves=None):
        """{house id: [reason]}: everything but live birds that keeps each house from the batch `flock`, or from the
        flock that will be created under the name `new_batch`."""
        flock = flock or self.env['stock.lot']
        open_moves = self._farm_get_open_move_blockers(flock, new_batch, moves or self.env['stock.move'])
        documents = self._farm_get_pending_house_blockers(flock)
        return {house.id: open_moves[house.id] + documents[house.id] for house in self}

    def _farm_get_unavailability(self, flock=None, new_batch=False, moves=None):
        """Why the house cannot take the batch now (empty when it can)."""
        self.ensure_one()
        flock = flock or self.env['stock.lot']
        batch = flock.name or new_batch or _("another batch")
        others = {lot: birds for lot, birds in self._farm_get_birds_by_lot()[self.id].items()
                  if not flock or lot != flock}
        if others:
            return _(
                "%(house)s cannot take %(batch)s: it still holds %(birds)s. A house holds one batch at a time. "
                "Clear it to 0 birds first (harvest, cull, sale, mortality or transfer), or choose another house.",
                house=self.display_name, batch=batch, birds=self._farm_describe_birds(others))
        blockers = self._farm_get_blockers(flock, new_batch, moves)[self.id]
        if blockers:
            return _("%(house)s cannot take %(batch)s yet, cleanup is required:\n%(reasons)s",
                     house=self.display_name, batch=batch, reasons="\n".join(f"- {reason}" for reason in blockers))
        return ""

    def _farm_check_available_for_batch(self, flock=None, new_batch=False, moves=None):
        """Refuse a second batch in the house: no live bird of another batch, and nothing of it pending."""
        reason = self._farm_get_unavailability(flock, new_batch, moves)
        if reason:
            raise UserError(reason)

    # -------------------------------------------------------------------------
    # ACTIONS
    # -------------------------------------------------------------------------
    def action_allocate_birds(self):
        """Manager button on a brooding nursery: open the wizard that moves its flock into the farm's cages."""
        self.ensure_one()
        if not self.env.su and not self.env.user.has_group('top_farm_core.group_farm_manager'):
            raise AccessError(_("Only Farm Managers can allocate birds to cages."))
        if self.farm_hierarchy_level != 'brooding':
            raise UserError(_("Birds are allocated to cages from a 'Brooding Nursery', not from '%s'.",
                              self.display_name))
        return {
            'type': 'ir.actions.act_window',
            'name': _("Allocate Flock to Cages"),
            'res_model': 'farm.cage.allocation.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_brooding_location_id': self.id},
        }

    def action_view_cages(self):
        """Action for smart button to view the cages of a farm or shed."""
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('top_farm_core.action_top_farm_locations')
        action['name'] = action['display_name'] = _("Cages of %s", self.display_name)
        action['domain'] = [('id', 'child_of', self.id), ('farm_hierarchy_level', '=', 'cage')]
        action['context'] = {'default_farm_hierarchy_level': 'cage', 'default_location_id': self.id}
        return action

    def action_view_live_birds(self):
        """Action for smart button to view quants of live birds."""
        self.ensure_one()
        action = self.env['stock.quant']._get_quants_action()
        action['name'] = action['display_name'] = _("Live Birds in %s", self.display_name)
        action['domain'] = [
            ('location_id', 'child_of', self.id),
            ('product_id.is_farm_bird', '=', True),
        ]
        return action

    def action_view_flocks(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('top_farm_core.action_farm_flock_lots')
        action['name'] = action['display_name'] = _("Flocks in %s", self.display_name)
        action['domain'] = [('id', 'in', self._get_flock_lots().ids)]
        action['context'] = {'create': False}
        return action
