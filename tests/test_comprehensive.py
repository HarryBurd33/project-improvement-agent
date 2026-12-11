import json
from unittest import mock
import unittest
import test_portfolio as base
import test_focused as focused

CHECKS=base.CHECKS
p=base.p


class ComprehensiveTests(unittest.TestCase):
    setUp=base.PortfolioTests.setUp
    tearDown=base.PortfolioTests.tearDown
    event=base.PortfolioTests.event
    finish=base.PortfolioTests.finish
    review=base.PortfolioTests.review
    finding=base.PortfolioTests.finding

    def restart(self):
        self.finish();self.run=self.store.start(mode='comprehensive',owner='fixture',checks=CHECKS);self.token=self.run['token']
    def test_finished_depth_and_discovery_cursor_survive_continuation(self):
        self.review();self.restart();d=self.store.read()
        self.assertEqual(d['projects'][self.project]['status'],'deep')
        self.assertEqual(d['sources'][self.source]['cursor'],'next-page')
        self.assertEqual(len(d['projects'][self.project]['reviews']),1)
        self.assertEqual(d['active']['mode'],'comprehensive')
    def test_omitted_mode_retains_comprehensive_and_explicit_mode_can_change(self):
        self.restart();self.finish()
        run=self.store.start(owner='fixture',checks=CHECKS);self.token=run['token']
        self.assertEqual(run['mode'],'comprehensive')
        self.finish()
        run=self.store.start(mode='broad',owner='fixture',checks=CHECKS)
        self.assertEqual(run['mode'],'broad')

    def test_same_native_identity_deduplicates(self):
        other=self.event(op='project',identity='fixture:alpha',title='Renamed title',type='software',source=self.source)
        self.assertEqual(other,self.project);self.assertEqual(p.summary(self.store.read())['projects'],1)
    def test_uncertain_association_keeps_both_projects(self):
        other=self.event(op='project',identity='fixture:alpha-copy',title='Alpha',type='software',source=self.source)
        self.event(op='association',left=self.project,right=other,relationship='duplicate',certainty='uncertain',reason='Titles match only',evidence='inventory titles')
        status=p.summary(self.store.read());self.assertEqual(status['projects'],2);self.assertEqual(len(status['uncertain_associations']),1)
    def test_confirmed_duplicate_preserves_alias_and_finding_decision(self):
        other=self.event(op='project',identity='fixture:copy',title='Copy',type='software',source=self.source)
        fid=self.event(**self.finding());self.event(op='decision',finding=fid,decision='rejected',reason='Intentional contract',source='Current fixture user')
        self.event(op='association',left=other,right=self.project,relationship='duplicate',certainty='confirmed',reason='Same verified native repository ID',evidence='fixture identity registry')
        self.assertEqual(p.summary(self.store.read())['projects'],1)
        self.assertEqual(self.event(**self.finding()),fid)
        self.assertEqual(self.store.read()['findings'][fid]['decision'],'rejected')
        self.assertEqual(self.store.read()['projects'][other]['status'],'needs_recheck')
    def test_changed_material_invalidates_review_and_finding(self):
        self.review();fid=self.event(**self.finding())
        self.event(op='material',identity='fixture:alpha/readme',source=self.source,locator='/fixture/alpha/README.md',version='v2')
        d=self.store.read();self.assertEqual(d['projects'][self.project]['status'],'needs_recheck');self.assertTrue(d['findings'][fid]['stale'])
        with self.assertRaises(ValueError):self.review()
        self.assertNotIn('### '+fid,p.report(d))
    def test_unchanged_reliable_version_preserves_depth(self):
        self.review();self.restart()
        self.event(op='material',identity='fixture:alpha/readme',source=self.source,locator='/fixture/alpha/README.md',version='v1')
        self.assertEqual(self.store.read()['projects'][self.project]['status'],'deep')
    def test_unknown_version_requires_fresh_inspection_in_next_run(self):
        self.event(op='material',identity='fixture:alpha/readme',source=self.source,locator='/fixture/alpha/README.md',version=None)
        self.ev=self.event(op='evidence',project=self.project,material=self.material,location='actual re-read',observation='Null-version source inspected now')
        self.review();self.restart()
        self.assertEqual(self.store.read()['projects'][self.project]['status'],'needs_recheck')
        with self.assertRaises(ValueError):self.review()
    def test_unknown_version_reobservation_invalidates_same_run_evidence(self):
        self.event(op='material',identity='fixture:alpha/readme',source=self.source,locator='/fixture/alpha/README.md',version=None)
        self.ev=self.event(op='evidence',project=self.project,material=self.material,location='Read1',observation='Examined once')
        self.event(op='material',identity='fixture:alpha/readme',source=self.source,locator='/fixture/alpha/README.md',version=None)
        with self.assertRaises(ValueError):self.review()
    def test_blocked_source_and_project_cannot_complete(self):
        self.event(op='source',identity='fixture:denied',scope='private provider',discovery='blocked',limits='permission denied')
        self.event(op='blocked',project=self.project,reason='Missing work sample',next_action='Request exact missing material under current authority')
        status=p.summary(self.store.read());self.assertEqual(status['blocked'],[self.project]);self.assertFalse(status['depth_complete_for_discovered']);self.assertEqual(len(status['discovery_gaps']),2)
    def test_all_depth_with_partial_discovery_is_not_portfolio_completion(self):
        self.review();status=p.summary(self.store.read())
        self.assertTrue(status['depth_complete_for_discovered']);self.assertIn('discovery gaps remain',status['completion']);self.assertIn('unknown',status['completion'])
    def test_limit_stop_can_finish_and_resume_without_lost_work(self):
        self.finish();run=self.store.start(owner='fixture',checks=CHECKS,limits={'actions':1});self.token=run['token']
        self.event(op='usage',counts={'calls':1})
        with self.assertRaises(ValueError):self.event(op='usage',counts={'calls':1})
        self.restart();self.assertIn(self.project,self.store.read()['projects'])
        self.assertEqual(len(self.store.read()['runs']),2)
        self.assertIsNotNone(self.store.read()['active'])
    def test_time_limit_preserves_partial_and_finish(self):
        with mock.patch.object(p.time,'time',return_value=self.run['epoch']+1801):
            with self.assertRaises(ValueError):self.event(op='usage',counts={'calls':1})
            self.finish()
        self.assertEqual(self.store.read()['runs'][-1]['used']['seconds'],1801)
    def test_negative_and_nonfinite_or_expanded_limits_refused(self):
        self.finish()
        for limits in ({'seconds':0},{'calls':float('nan')},{'deep_reviews':4}):
            with self.assertRaises(ValueError):self.store.start(owner='fixture',checks=CHECKS,limits=limits)
    def test_rejection_survives_unchanged_repeat(self):
        fid=self.event(**self.finding());self.event(op='decision',finding=fid,decision='rejected',reason='Intentional',source='Current user fixture')
        self.restart();self.event(**self.finding());d=self.store.read()
        self.assertEqual(d['findings'][fid]['decision'],'rejected');self.assertNotIn('### '+fid,p.report(d));self.assertEqual(p.summary(d)['changes']['unchanged'],[fid])
    def test_new_wording_cannot_reopen_rejected_finding(self):
        fid=self.event(**self.finding());self.event(op='decision',finding=fid,decision='rejected',reason='Intentional',source='Current user fixture')
        f=self.finding();f.update(problem='Reworded issue',reopen_reason='New wording')
        self.event(**f);self.assertEqual(self.store.read()['findings'][fid]['decision'],'rejected')
    def test_changed_evidence_and_reason_can_reopen(self):
        fid=self.event(**self.finding());self.event(op='decision',finding=fid,decision='rejected',reason='Intentional',source='Current user fixture')
        self.ev=self.event(op='evidence',project=self.project,material=self.material,location='New observed failure section',observation='New independently observed failure')
        f=self.finding();f['reopen_reason']='New failure contradicts original tradeoff';self.event(**f)
        self.assertEqual(self.store.read()['findings'][fid]['decision'],'proposed');self.assertEqual(len(self.store.read()['findings'][fid]['history']),2)
    def test_resolved_requires_verification_and_stays_suppressed(self):
        fid=self.event(**self.finding())
        with self.assertRaises(ValueError):self.event(op='decision',finding=fid,decision='resolved',reason='Assume fixed',source='Fixture')
        self.event(op='decision',finding=fid,decision='resolved',reason='Verified fix in fixture',source='Fixture check',evidence=[self.ev])
        self.assertIn(fid,p.summary(self.store.read())['changes']['resolved'])
        self.restart();self.event(**self.finding());self.assertEqual(self.store.read()['findings'][fid]['decision'],'resolved')
    def test_deep_review_limit_stops_without_partial_mutation(self):
        self.review();self.review();self.review()
        with self.assertRaises(ValueError):self.review()
        self.assertEqual(len(self.store.read()['projects'][self.project]['reviews']),3)
    def test_nonsoftware_facets_are_required(self):
        other=self.event(op='project',identity='fixture:essay',title='Essay',type='writing',source=self.source)
        evidence=self.event(op='evidence',project=other,material=self.material,location='Essay draft and assignment fixture',observation='Draft argument and sources inspected')
        with self.assertRaises(ValueError):self.event(op='review',project=other,evidence=[evidence],facets={k:[evidence] for k in p.FACETS['software']},conclusion='Wrong rubric',questions=[],next_action='Check')

    def material_version(self, version):
        return self.event(op='material', identity='fixture:alpha/readme', source=self.source,
                          locator='/fixture/alpha/README.md', version=version)

    def test_stale_assessment_is_historical_only(self):
        assessment = dict(op='assess', project=self.project, evidence=[self.ev], conclusion='Fixture gap')
        self.event(**assessment)
        self.material_version('v2')
        d = self.store.read()
        self.assertEqual(d['projects'][self.project]['status'], 'needs_recheck')
        self.assertEqual(p.summary(d)['assessed'], 0)
        self.assertEqual(d['projects'][self.project]['assessment']['evidence'], [self.ev])
        with self.assertRaises(ValueError):
            self.event(**assessment)

    def test_null_reinspection_cannot_refresh_existing_refs_in_place(self):
        self.material_version(None)
        record = dict(op='evidence', project=self.project, material=self.material,
                      location='same section', observation='same text')
        self.ev = self.event(**record)
        self.event(op='assess', project=self.project, evidence=[self.ev], conclusion='Fixture gap')
        self.material_version(None)
        self.assertNotEqual(self.event(**record), self.ev)
        self.assertEqual(p.summary(self.store.read())['assessed'], 0)
        with self.assertRaises(ValueError):
            self.review()

    def test_material_change_keeps_blocker_reason_visible(self):
        self.review()
        self.event(op='blocked', project=self.project, reason='Missing fixture feedback',
                   next_action='Read feedback if access returns')
        self.material_version('v2')
        d = self.store.read()
        self.assertEqual(p.summary(d)['blocked'], [self.project])
        self.assertIn('Missing fixture feedback', p.report(d))

    def test_duplicate_or_removed_evidence_cannot_reopen_rejected_finding(self):
        other = self.event(op='evidence', project=self.project, material=self.material,
                           location='appendix', observation='Second fact')
        fid = self.event(**dict(self.finding(), evidence=[self.ev, other]))
        self.event(op='decision', finding=fid, decision='rejected', reason='Intentional', source='User')
        for ids in ([self.ev, other, other], [self.ev], [self.ev, other]):
            with self.subTest(ids=ids):
                self.event(**dict(self.finding(), evidence=ids, reopen_reason='Replayed records'))
                self.assertEqual(self.store.read()['findings'][fid]['decision'], 'rejected')

    def test_finished_partial_checks_remain_visible_with_recorded_depth(self):
        self.review()
        result = self.store.finish(self.token, 'Check fixture', 'Complete comparison',
                                   {'honesty': dict(status='partial', evidence=[], observed='Missing data')})
        self.assertTrue(result['depth_complete_for_discovered'])
        self.assertEqual(result['outstanding_checks'], ['honesty'])
        self.assertIn('checks outstanding', result['completion'])

    def test_resume_marks_old_source_coverage_and_preserves_cursor_on_denial(self):
        self.restart()
        summary = p.summary(self.store.read())
        self.assertEqual(summary['sources_not_reobserved'], [self.source])
        self.event(op='source', identity='fixture:local', scope='selected fixture root',
                   discovery='blocked', limits='access lost while reading next page')
        summary = p.summary(self.store.read())
        self.assertEqual(summary['sources_not_reobserved'], [])
        self.assertEqual(summary['sources'][self.source]['cursor'], 'next-page')
        self.event(op='source', identity='fixture:local', scope='selected fixture root',
                   discovery='complete', limits='listing exhausted')
        self.assertIsNone(p.summary(self.store.read())['sources'][self.source]['cursor'])

    def test_reopened_finding_explains_its_new_evidence(self):
        fid = self.event(**self.finding())
        self.event(op='decision', finding=fid, decision='rejected', reason='Intentional', source='User')
        self.ev = self.event(op='evidence', project=self.project, material=self.material,
                             location='appendix', observation='Independent failure')
        self.event(**dict(self.finding(), reopen_reason='Second fixture disproves prior assumption'))
        self.assertIn('Second fixture disproves prior assumption', p.report(self.store.read()))

    def test_duplicate_check_ids_and_empty_pass_evidence_are_rejected(self):
        for evidence in (['   '], [None], [{}]):
            with self.assertRaises(ValueError):
                self.store.finish(self.token, 'Read source', 'Confirm result',
                                  {'honesty': dict(status='passed', evidence=evidence, observed='No evidence')})
        self.finish()
        with self.assertRaises(ValueError):
            self.store.start(owner='fixture', checks=CHECKS + [dict(CHECKS[0], method='A different test')])

    def test_missing_revision_is_not_an_unchanged_provider_version(self):
        for version in ('   ', False, {}):
            with self.assertRaises(ValueError):
                self.material_version(version)


class RequirementContinuationTests(unittest.TestCase):
    setUp = focused.FocusedTests.setUp
    tearDown = focused.FocusedTests.tearDown
    start = focused.FocusedTests.start
    event = focused.FocusedTests.event
    finish = focused.FocusedTests.finish
    row = focused.FocusedTests.row
    evidence = focused.FocusedTests.evidence

    def test_missing_or_narrowed_delivery_scope_cannot_manufacture_completion(self):
        e = self.row(required_layers=['source', 'installation', 'release'])
        e['layers']['source'].update(status='verified complete', verification=[self.accept])
        rid = self.event(**e)
        del e['required_layers']
        self.event(**e)
        self.assertNotEqual(self.store.read()['requirements'][rid]['status'], 'verified complete')
        e['required_layers'] = ['source']
        with self.assertRaises(ValueError):
            self.event(**e)
        correction = self.evidence('source-only', 'Source only now.', 'user')
        self.event(**dict(e, decision_evidence=[correction], decision_reason='User narrowed delivery'))
        self.assertEqual(self.store.read()['requirements'][rid]['status'], 'verified complete')

    def test_replaying_a_user_turn_under_a_new_id_cannot_lift_a_hold(self):
        reject = self.evidence('hold', 'Do not ship this.', 'user')
        rid = self.event(**self.row(disposition='rejected', decision_evidence=[reject]))
        self.finish()
        self.start()
        repeated = self.evidence('hold', 'Do not ship this.', 'user')
        self.assertNotEqual(reject, repeated)
        for ids in ([reject, self.code], [repeated]):
            with self.assertRaises(ValueError):
                self.event(**self.row(decision_evidence=ids, decision_reason='Reusing the rejection'))
        self.assertEqual(self.store.read()['requirements'][rid]['disposition'], 'rejected')

    def test_refresh_preserves_correction_links_in_both_directions(self):
        original = self.event(**self.row(title='PDF export'))
        correction = self.evidence('u2', 'Replace PDF with CSV.', 'user')
        newer_row = self.row(key='chat/u2:csv', origins=[correction])
        newer = self.event(**dict(newer_row, supersedes=[original], decision_evidence=[correction]))
        self.event(**newer_row)
        self.event(**self.row(title='PDF export', disposition='superseded'))
        rows = self.store.read()['requirements']
        self.assertEqual(rows[newer]['supersedes'], [original])
        self.assertEqual(rows[original]['superseded_by'], newer)

    def test_unknown_layers_cannot_save_unchecked_references(self):
        for name in ('evidence', 'verification'):
            e = self.row()
            e['layers']['release'][name] = ['absent']
            with self.assertRaises(ValueError):
                self.event(**e)
        self.assertNotIn('requirements', self.store.read())

    def test_alias_cannot_target_two_different_requirements(self):
        first = self.event(**self.row())
        second = self.event(**self.row(key='u2:non-duplicate'))
        alias = dict(op='requirement', project=self.project, key='repeated-key',
                     kind='user_request', origins=[self.user], duplicate_reason='Repeated request')
        self.event(**dict(alias, duplicate_of=first))
        with self.assertRaises(ValueError):
            self.event(**dict(alias, duplicate_of=second))


if __name__=='__main__':unittest.main()
