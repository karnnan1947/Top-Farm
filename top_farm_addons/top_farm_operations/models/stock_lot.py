# -*- coding: utf-8 -*-
from datetime import timedelta

from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

from odoo.addons.top_farm_core.models.stock_lot import (
    BROILER_LIVE_STAGES, FLOCK_END_STAGES, POINT_OF_LAY_ACTIVITY)

from ..wizard.farm_broiler_harvest_wizard import BROILER_HARVEST_STAGES, LAYER_CULL_STAGES


class StockLot(models.Model):
    _inherit = 'stock.lot'

    farm_flock_lot_id = fields.Many2one(
        'stock.lot', string='Parent Flock', index='btree_not_null', copy=False, readonly=True,
        help="Flock that laid the eggs of this lot. Set when the egg collection creates the lot; "
             "never parsed from the lot name.")
    farm_production_date = fields.Date(
        string='Egg Production Date', index='btree_not_null', copy=False, readonly=True)
    rolling_hen_day_pct = fields.Float(
        string='Rolling Hen-Day (%)', compute='_compute_rolling_hen_day', digits=(16, 1),
        help="Eggs over live bird days of the flock's cages on the rolling window of the Top Farm settings, "
             "up to today. The Laying Phase benchmark is checked against it.")

    # Harvests (meat MOs) of a broiler batch, cullings of a layer flock, and the broiler batch economics
    broiler_harvest_ids = fields.One2many('mrp.production', 'farm_broiler_lot_id', string='Harvests')
    broiler_harvest_count = fields.Integer(string='Harvest Count', compute='_compute_broiler_harvest')
    broiler_harvested_birds = fields.Integer(string='Birds Harvested', compute='_compute_broiler_harvest')
    broiler_harvested_weight = fields.Float(
        string='Meat Harvested (kg)', compute='_compute_broiler_harvest', digits=(16, 2))
    broiler_harvest_avg_weight = fields.Float(
        string='Avg Harvest Weight (kg)', compute='_compute_broiler_harvest', digits=(16, 3))
    broiler_released_cost = fields.Monetary(
        string='Batch Cost Released to Meat', compute='_compute_broiler_harvest', currency_field='currency_id',
        help="Stock value the harvests gave to the meat: the cost of the birds harvested (for a layer flock, the "
             "stock value of the hens culled).")
    broiler_feed_qty = fields.Float(
        string='Feed Consumed (kg)', compute='_compute_broiler_harvest', digits=(16, 2),
        help="Feed of the batch's confirmed feed logs.")
    broiler_fcr = fields.Float(
        string='FCR', compute='_compute_broiler_harvest', digits=(16, 3),
        help="Feed Conversion Ratio: kg of feed per kg of live weight produced (meat harvested plus the estimated "
             "biomass still in the shed).")
    broiler_sale_amount = fields.Monetary(
        string='Meat Sales', compute='_compute_broiler_harvest', currency_field='currency_id',
        help="Untaxed amount of the sales orders recorded with the harvests.")
    broiler_gross_margin = fields.Monetary(
        string='Batch Gross Margin', compute='_compute_broiler_harvest', currency_field='currency_id',
        help="Meat sales less the batch cost released to the meat.")
    broiler_margin_pct = fields.Float(string='Gross Margin (%)', compute='_compute_broiler_harvest', digits=(16, 2))

    def _compute_rolling_hen_day(self):
        for lot in self:
            lot.rolling_hen_day_pct = lot._origin._get_rolling_hen_day()[0] if lot.is_flock_batch else 0.0

    @api.depends('broiler_avg_weight')
    def _compute_broiler_harvest(self):
        flocks = self._origin.filtered('is_flock_batch')
        broilers = flocks.filtered(lambda l: l.flock_type == 'broiler')
        # harvests of broiler batches and cullings of layer flocks
        harvests = self.env['mrp.production'].sudo().search(
            [('farm_broiler_lot_id', 'in', flocks.ids), ('state', '=', 'done')]).grouped('farm_broiler_lot_id')
        feed = dict(self.env['farm.feed.log'].sudo()._read_group(
            [('flock_lot_id', 'in', broilers.ids), ('state', '=', 'reconciled')],
            ['flock_lot_id'], ['total_feed_qty:sum'])) if broilers else {}
        for lot in self:
            batch = lot._origin
            productions = harvests.get(batch, self.env['mrp.production'])
            birds = sum(productions.mapped('farm_broiler_bird_count'))
            weight = sum(productions.mapped('farm_broiler_weight_kg'))
            released = sum(productions.mapped('farm_broiler_batch_cost'))
            
            # Find sales orders linked to the batch either through productions or directly
            sale_orders = productions.farm_broiler_sale_id.filtered(lambda so: so.state != 'cancel')
            if 'farm_broiler_lot_id' in self.env['sale.order']._fields:
                direct_sales = self.env['sale.order'].sudo().search([
                    ('farm_broiler_lot_id', '=', batch.id),
                    ('state', '!=', 'cancel'),
                    ('id', 'not in', sale_orders.ids),
                ])
                sale_orders |= direct_sales
            sales = 0.0
            for order in sale_orders:
                sales += order.currency_id._convert(
                    order.amount_untaxed, lot.currency_id, order.company_id, fields.Date.to_date(order.date_order))
            feed_qty = feed.get(batch, 0.0) if batch in broilers else 0.0
            produced = weight + (lot.broiler_estimated_biomass if lot.flock_stage in BROILER_LIVE_STAGES else 0.0)
            lot.broiler_harvest_count = len(productions)
            lot.broiler_harvested_birds = birds
            lot.broiler_harvested_weight = weight
            lot.broiler_harvest_avg_weight = weight / birds if birds else 0.0
            lot.broiler_released_cost = released
            lot.broiler_feed_qty = feed_qty
            lot.broiler_fcr = round(feed_qty / produced, 3) if produced else 0.0
            lot.broiler_sale_amount = sales
            lot.broiler_gross_margin = sales - released if sales else 0.0
            lot.broiler_margin_pct = (sales - released) / sales * 100.0 if sales else 0.0

    def _get_broiler_pool_releases(self):
        """Each harvest takes the birds' share of the Broiler Cost Pool into the meat."""
        releases = super()._get_broiler_pool_releases()
        if self.ids:
            for lot, amount in self.env['mrp.production'].sudo()._read_group(
                    [('farm_broiler_lot_id', 'in', self.ids), ('state', '=', 'done')],
                    ['farm_broiler_lot_id'], ['farm_broiler_pool_cost:sum']):
                releases[lot.id] = releases.get(lot.id, 0.0) + amount
        return releases

    def _farm_check_accepts_logs(self):
        """A spent flock or a closed batch takes no new feed, medication or egg collection."""
        self.ensure_one()
        if self.flock_stage in FLOCK_END_STAGES:
            stages = dict(self._fields['flock_stage']._description_selection(self.env))
            raise UserError(_(
                "%(flock)s is %(stage)s: no feed, medication or egg collection can be confirmed for it any more.",
                flock=self.name, stage=stages[self.flock_stage]))

    def _farm_harvest_stages(self):
        """Stages the birds of the flock can be converted into meat in: a broiler batch once it is Growing (never
        in Brooding), a layer flock while it is Laying or Spent."""
        self.ensure_one()
        return LAYER_CULL_STAGES if self.flock_type == 'layer' else BROILER_HARVEST_STAGES

    def _farm_check_harvestable(self):
        self.ensure_one()
        if self.is_flock_batch and self.flock_stage in self._farm_harvest_stages():
            return
        if self.flock_type == 'layer':
            raise UserError(_("%s is not a layer flock in the Laying or Spent stage: its hens cannot be culled "
                              "into meat.", self.display_name))
        if self.flock_type == 'broiler' and self.flock_stage == 'brooding':
            raise UserError(_("Batch %s is still Brooding: click Start Growing before its first harvest.", self.name))
        raise UserError(_("%s is not a broiler batch in the Growing or Harvesting stage.", self.display_name))

    def action_open_broiler_harvest_wizard(self):
        """Manager button: record a harvest (birds and weight) and convert the birds into meat by weight. A
        broiler batch in Growing or Harvesting gives broiler meat; a layer flock in Laying or Spent gives Layer
        Live Weight (culling of all or part of its hens)."""
        self.ensure_one()
        if not self.env.su and not self.env.user.has_group('top_farm_core.group_farm_manager'):
            raise AccessError(_("Only Farm Managers can record a harvest or a culling."))
        self._farm_check_harvestable()
        layer = self.flock_type == 'layer'
        if not self.live_bird_count:
            if layer:
                raise UserError(_("Flock %s has no live birds left to cull.", self.name))
            raise UserError(_("Batch %s has no live birds left to harvest: close it instead.", self.name))
        return {
            'name': _("Cull Hens & Convert to Live Weight") if layer else _("Record Broiler Harvest & Meat Conversion"),
            'type': 'ir.actions.act_window',
            'res_model': 'farm.broiler.harvest.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_flock_lot_id': self.id,
                'default_average_weight': 0.0 if layer else self.broiler_avg_weight,
                'default_price_per_kg': 0.0 if layer else self.broiler_market_rate,
            },
        }

    def action_view_broiler_harvests(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('mrp.mrp_production_action')
        action['display_name'] = _("Cullings of %s", self.name) if self.flock_type == 'layer' \
            else _("Harvests of %s", self.name)
        action['domain'] = [('farm_broiler_lot_id', '=', self.id)]
        action['context'] = {'create': False}
        return action

    def _get_rolling_hen_day(self, end_date=None):
        """(hen-day %, eggs, live bird days) of the flock over the rolling window ending on `end_date`.
        Each cage holding the flock counts its birds once per day: the collection's snapshot when the cage was
        collected, else the flock's birds in it now with no eggs, so a day without a harvest pulls the rate down."""
        self.ensure_one()
        if not self.id:
            return 0.0, 0, 0
        company = self.company_id or self.env.company
        end = end_date or fields.Date.context_today(self)
        start = end - timedelta(days=company.laying_rolling_days - 1)
        if self.cage_allocation_date:
            start = max(start, self.cage_allocation_date)
        if start > end:
            return 0.0, 0, 0
        collections = self.env['farm.egg.collection'].sudo().search([
            ('flock_lot_id', '=', self.id), ('state', '=', 'done'), ('date', '>=', start), ('date', '<=', end)])
        eggs = sum(collections.mapped('total_egg_qty'))
        collected = {(c.cage_location_id.id, c.date): c.confirmed_live_bird_count for c in collections}
        bird_days = sum(collected.values())
        cages = self.flock_location_ids.filtered(lambda l: l.farm_hierarchy_level == 'cage')
        birds_now = cages._get_live_bird_counts(self)
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            bird_days += sum(birds for cage_id, birds in birds_now.items() if (cage_id, day) not in collected)
        rate = round(eggs / bird_days * 100.0, 2) if bird_days else 0.0
        return rate, eggs, bird_days

    # -------------------------------------------------------------------------
    # LAYING TRANSITION ENGINE (50 % hen-day benchmark)
    # -------------------------------------------------------------------------
    def _farm_check_laying_transition(self, end_date=None):
        """Rearing flocks that are old enough and sustain the hen-day benchmark: alert the Farm Managers once,
        or start the Laying Phase in automatic mode. The calendar never forces the transition."""
        for flock in self.filtered(lambda l: l.is_flock_batch and l.flock_stage == 'rearing'):
            if flock.flock_type == 'layer' and (flock._get_brooding_locations() or not flock._get_cage_locations()):
                continue
            company = flock.company_id or self.env.company
            if not flock.farm_arrival_date or flock.flock_age_weeks < company.laying_min_age_weeks:
                continue
            rate, eggs, bird_days = flock._get_rolling_hen_day(end_date)
            if rate < company.laying_hen_day_threshold_pct:
                continue
            if company.laying_transition_mode == 'automatic':
                flock._start_laying_phase(automatic=True, reason=_(
                    "The %(days)s-day rolling hen-day rate reached %(rate)s%% (%(eggs)s eggs over %(bird_days)s "
                    "live bird days; benchmark %(threshold)s%%).",
                    days=company.laying_rolling_days, rate=f"{rate:.1f}", eggs=eggs, bird_days=bird_days,
                    threshold=f"{company.laying_hen_day_threshold_pct:g}"))
            elif not flock.laying_notification_sent:
                flock._send_laying_ready_alert(rate)

    def _send_laying_ready_alert(self, rate):
        """Post the point-of-lay alert and give each Farm Manager a To-Do on the flock."""
        self.ensure_one()
        company = self.company_id or self.env.company
        note = Markup("<p>%s</p><p>%s</p>") % (
            _("Flock %(flock)s has reached %(rate)s%% laying production (%(days)s-day rolling hen-day, "
              "benchmark %(threshold)s%%) at %(age)s weeks. Ready to transition to Laying Phase.",
              flock=self.name, rate=f"{rate:.1f}", days=company.laying_rolling_days,
              threshold=f"{company.laying_hen_day_threshold_pct:g}", age=f"{self.flock_age_weeks:.1f}"),
            _("A Farm Manager confirms it with Start Laying Phase: the pre-laying investment is then locked "
              "and the daily feed becomes a component of the eggs."),
        )
        managers = self.env.ref('top_farm_core.group_farm_manager').all_user_ids.filtered(
            lambda u: u.active and not u.share and company in u.company_ids)
        for manager in managers:
            self.activity_schedule(POINT_OF_LAY_ACTIVITY, note=note, user_id=manager.id)
        self.message_post(body=note, subtype_xmlid='mail.mt_note', partner_ids=managers.partner_id.ids)
        self.laying_notification_sent = True

    @api.model
    def _cron_check_laying_transition(self):
        """Daily check of the rearing flocks on complete days only (up to yesterday): today's harvests may
        not be entered yet."""
        yesterday = fields.Date.context_today(self) - timedelta(days=1)
        flocks = self.search([('is_flock_batch', '=', True), ('flock_stage', '=', 'rearing')])
        flocks._farm_check_laying_transition(yesterday)

    def action_view_egg_collections(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('top_farm_operations.action_farm_egg_collection')
        action['domain'] = [('flock_lot_id', '=', self.id)]
        action['context'] = {'default_flock_lot_id': self.id}
        return action

    def action_view_feed_logs(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('top_farm_operations.action_farm_feed_log')
        action['domain'] = [('flock_lot_id', '=', self.id)]
        action['context'] = {'default_flock_lot_id': self.id}
        return action

    flock_egg_stock_qty = fields.Integer(
        string='Eggs on Hand', compute='_compute_flock_egg_stock',
        help="On-hand egg units produced by this flock across all internal egg storage locations.")

    def _compute_flock_egg_stock(self):
        for lot in self:
            if not lot.is_flock_batch or lot.flock_type != 'layer':
                lot.flock_egg_stock_qty = 0
                continue
            egg_lots = self.search([('farm_flock_lot_id', '=', lot.id)])
            if egg_lots:
                quants = self.env['stock.quant'].search([
                    ('lot_id', 'in', egg_lots.ids),
                    ('location_id.usage', '=', 'internal'),
                ])
                lot.flock_egg_stock_qty = round(sum(quants.mapped('quantity')))
            else:
                lot.flock_egg_stock_qty = 0

    def action_view_egg_stock(self):
        self.ensure_one()
        egg_lots = self.search([('farm_flock_lot_id', '=', self.id)])
        action = self.env['ir.actions.act_window']._for_xml_id('stock.stock_quant_action')
        action['domain'] = [('lot_id', 'in', egg_lots.ids), ('location_id.usage', '=', 'internal')]
        action['context'] = {
            'search_default_internal_loc': 1,
            'search_default_productgroup': 1,
            'search_default_locationgroup': 1,
        }
        action['name'] = _("Egg Stock: %s", self.display_name)
        return action

    def _compute_can_rollback(self):
        super()._compute_can_rollback()
        flocks = self.filtered('is_flock_batch')
        if not flocks:
            return
        for lot in flocks:
            if lot.flock_type == 'broiler':
                if lot.broiler_harvest_count > 0:
                    lot.can_rollback_to_brooding = False
            elif lot.flock_type == 'layer':
                egg_count = self.env['farm.egg.collection'].search_count(
                    [('flock_lot_id', '=', lot.id), ('state', '=', 'done')])
                if egg_count > 0 or lot.broiler_harvest_count > 0:
                    lot.can_rollback_to_brooding = False
                    lot.can_rollback_to_rearing = False
