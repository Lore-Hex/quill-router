"""Versioned, organization-shared Axiom growth dashboards and query QA."""
import argparse
import datetime as dt
import json
import urllib.error
import uuid
from pathlib import Path

from scripts.axiom_growth.admin_api import api, query

DATASET='trustedrouter-marketing'
INPUT_LIMIT=1000000
TABLE=f"['{DATASET}']"
ACQUISITION=TABLE+" | where event startswith 'acquisition.'"
EVENT_SHARDS=tuple(ACQUISITION+f" | where hash(tostring(event_id),2)=={i}" for i in range(2))
ONBOARDING_SOURCE=TABLE+" | where event in ('acquisition.onboarding_call_started','acquisition.onboarding_call_succeeded','acquisition.onboarding_call_failed')"


def source(event):
    return TABLE+f" | where event == '{event}'"


DECL="""declare query_parameters (source_filter:string = '', medium_filter:string = '', campaign_filter:string = '', landing_filter:string = '', visitor_filter:string = '', age_days:long = 0);
"""
FILTER="""
| where isempty(source_filter) or utm_source == source_filter
| where isempty(medium_filter) or utm_medium == medium_filter
| where isempty(campaign_filter) or utm_campaign == campaign_filter
| where isempty(landing_filter) or landing_path == landing_filter
| where isempty(visitor_filter) or anonymous_fingerprint == visitor_filter
"""
SNAPSHOT_FIELDS={
 'growth.journey': ['_time','anonymous_fingerprint','account_fingerprint','workspace_fingerprint','marketing_workspace_fingerprint','utm_source','utm_medium','utm_campaign','creative_id','landing_path','first_source','first_medium','first_landing_path','first_touch_basis','last_source','last_tagged_landing','referrer_domain','customer_domain','purchase_count','purchase_microdollars','linked_usage_days','linked_usage_calls','linked_input_tokens','linked_output_tokens','observed_through','first_observed_at','last_observed_at']+[s+'_at' for s in ['landing_engaged','sign_in_opened','signup_completed','api_key_created','first_call_started','first_call_failed','first_successful_api_call','checkout_started','payment_method_saved','credit_purchase_completed','retained_api_usage_7d']],
 'growth.daily_usage':['_time','anonymous_fingerprint','workspace_fingerprint','marketing_workspace_fingerprint','utm_source','utm_medium','utm_campaign','creative_id','landing_path','model','provider','successful_calls','input_tokens','output_tokens','usage_microdollars','first_call_at','last_call_at','identity_link_status'],
}
SNAPSHOT_FIELDS['growth.journey'] += [
    'first_utm_source', 'first_utm_medium', 'first_utm_campaign', 'first_creative_id',
    'first_referrer_domain', 'first_referrer_host', 'customer_domain_verified',
    'customer_domain_basis', 'first_purchase_at', 'experiment_id', 'experiment_cell_id',
    'identity_link_status',
]
SNAPSHOT_FIELDS['growth.daily_usage'] += ['account_fingerprint', 'experiment_id', 'experiment_cell_id']
SNAPSHOT_FIELDS['growth.daily_usage'] += ['billing_account_fingerprint', 'billing_identity_basis', 'billing_source', 'billing_owner_observed_at']
SNAPSHOT_FIELDS['growth.journey'] += ['experiment_exposed_at']
SNAPSHOT_FIELDS['growth.journey'] += ['first_gateway_attempt_at', 'first_gateway_http_error_at', 'first_gateway_http_status']
NEW_FIELDS = {'billing_account_fingerprint', 'billing_identity_basis', 'billing_source',
              'billing_owner_observed_at', 'experiment_exposed_at', 'first_gateway_attempt_at',
              'first_gateway_http_error_at', 'first_gateway_http_status'}


def snapshot(event):
    fields=', '.join(SNAPSHOT_FIELDS[event])
    extend = ', '.join(f"{f}=tostring(column_ifexists('{f}',''))" for f in SNAPSHOT_FIELDS[event] if f in NEW_FIELDS)
    defaults = ' | extend ' + extend if extend else ''
    return source(event) + defaults + f" | summarize arg_max(exported_at, {fields}) by event_id"


ACCOUNT_JOURNEYS = snapshot('growth.journey') + " | extend journey_key=iff(isnotempty(account_fingerprint), account_fingerprint, anonymous_fingerprint) | summarize arg_max(exported_at, " + ', '.join(SNAPSHOT_FIELDS['growth.journey']) + ") by journey_key"
JOURNEY=ACCOUNT_JOURNEYS+FILTER+"""
| where datetime_diff('day', now(), _time) >= age_days
| extend engaged=todatetime(landing_engaged_at), signup=todatetime(signup_completed_at), activated=todatetime(first_successful_api_call_at), paid=todatetime(credit_purchase_completed_at), returned=todatetime(retained_api_usage_7d_at)
| extend has_engaged=isnotnull(engaged), has_signup=isnotnull(signup), signup_after_engaged=isnotnull(signup) and isnotnull(engaged) and signup>=engaged, active_after_signup=isnotnull(activated) and isnotnull(signup) and activated>=signup, paid_after_signup=isnotnull(paid) and isnotnull(signup) and paid>=signup
"""
USAGE=snapshot('growth.daily_usage')+FILTER
# Console-only columns may not exist in the dataset yet; Axiom cannot carry a column_ifexists
# default through arg_max, so they are grouping keys (stable per event_id) instead.
EVENT_DEDUP="""
| extend device_category=tostring(column_ifexists('device_category','')), reward_action=tostring(column_ifexists('reward_action','')), page_path=tostring(column_ifexists('page_path',''))
| extend click_section=tostring(column_ifexists('click_section','')), click_kind=tostring(column_ifexists('click_kind','')), click_element=tostring(column_ifexists('click_element','')), destination_path=tostring(column_ifexists('destination_path','')), destination_host=tostring(column_ifexists('destination_host',''))
| summarize arg_max(exported_at, _time, event, anonymous_fingerprint, account_fingerprint, workspace_fingerprint, utm_source, utm_medium, utm_campaign, creative_id, landing_path, referrer_domain, customer_domain, amount_microdollars) by event_id, device_category, reward_action, page_path, click_section, click_kind, click_element, destination_path, destination_host
"""
# Shard on part of the original grouping key. All versions of a group reach the
# same arg_max, while visitor counts, filters, ratios and top-N remain global.
EVENT_UNION=EVENT_SHARDS[0]+EVENT_DEDUP+" | union ("+EVENT_SHARDS[1]+EVENT_DEDUP+")"
EVENTS=EVENT_UNION+FILTER
FRESH=source('growth.sync_completed')+" | summarize arg_max(_time, observed_through) | project Latest_export=todatetime(_time), Observed_through=todatetime(observed_through) | extend Minutes_behind=datetime_diff('minute',now(),Observed_through) | extend Status=iff(isnull(Observed_through) or Minutes_behind>15,'STALE: refresh delayed','Automatic refresh every 5 minutes')"
REWARD_STAGES=(
    ('acquisition.console_api_keys_viewed','1 API keys page views'),
    ('acquisition.social_rewards_invitation_viewed','2 Invitation impressions'),
    ('acquisition.social_rewards_opened','3 Rewards panel opens'),
    ('acquisition.social_reward_clicked','4 Action clicks (not verified follows)'),
    ('acquisition.social_reward_claimed','5 Granted rewards (server-confirmed credit; attributed workspaces only)'),
)
# The existing diagnostic-traffic tag. No staff or QA account list exists, so untagged internal
# activity is not excluded; see docs/marketing/axiom-data-quality.md.
INTERNAL_TAG="utm_medium == 'internal' or utm_source == 'test'"
CONSOLE_EVENTS=EVENTS+f"""| where event in ({', '.join(repr(e) for e,_ in REWARD_STAGES)})
| extend device_category=iff(isempty(device_category),'unknown',device_category), internal_tagged=({INTERNAL_TAG})
"""
CUSTOMER_CONSOLE=CONSOLE_EVENTS+"| where not(internal_tagged)\n"
# The page the visitor was on, not landing_path. Device type and the sign-in page are recorded
# from 2026-12 on; older rows show as unknown.
PAGES_QUERY=EVENTS+f"""| where event in ('acquisition.landing_viewed','acquisition.landing_engaged','acquisition.sign_in_opened') and not({INTERNAL_TAG})
| extend device_category=iff(isempty(device_category),'unknown',device_category), page_path=iff(isempty(page_path),'(unknown)',page_path)
| summarize Visitors=dcountif(anonymous_fingerprint,event=='acquisition.landing_viewed'), Engaged=dcountif(anonymous_fingerprint,event=='acquisition.landing_engaged'), Sign_in_openers=dcountif(anonymous_fingerprint,event=='acquisition.sign_in_opened') by page_path, device_category
| extend Sign_in_openers_per_100_engaged=iff(Engaged>0,round(100.0*Sign_in_openers/Engaged,1),real(null))
| sort by Visitors desc | take 200
"""
# Shared click tracker (dashboard.ts). Destination is a page name for same-site links and a
# host for outside links. Clicks are recorded from 2026-12 on.
CLICKS_QUERY=EVENTS+f"""| where event=='acquisition.page.clicked' and not({INTERNAL_TAG})
| extend device_category=iff(isempty(device_category),'unknown',device_category), page_path=iff(isempty(page_path),'(unknown)',page_path), Destination=case(isnotempty(destination_path),destination_path,isnotempty(destination_host),destination_host,'')
| summarize Clickers=dcount(anonymous_fingerprint), Clicks=count() by page_path, click_section, click_kind, click_element, Destination, device_category
| sort by Clickers desc | take 300
"""
DEVICE_QUERY=CUSTOMER_CONSOLE+"""| where event=='acquisition.console_api_keys_viewed' and isnotempty(account_fingerprint)
| summarize Desktop=countif(device_category=='desktop'), Mobile=countif(device_category=='mobile'), Tablet=countif(device_category=='tablet'), Unknown=countif(device_category=='unknown'), Views=count() by account_fingerprint
| extend Device_group=case(Desktop>0 and Mobile==0 and Tablet==0 and Unknown==0,'Desktop only',Mobile>0 and Desktop==0 and Tablet==0 and Unknown==0,'Mobile only',Tablet>0 and Desktop==0 and Mobile==0 and Unknown==0,'Tablet only',Unknown>0 and Desktop==0 and Mobile==0 and Tablet==0,'Unknown only','Multiple categories')
| summarize Accounts=count(), Page_views=sum(Views) by Device_group
"""
REWARDS_QUERY=CUSTOMER_CONSOLE+"| extend Stage=case("+', '.join(f"event=='{e}','{label}'" for e,label in REWARD_STAGES)+""", event)
| summarize Records=count(), Accounts=dcountif(account_fingerprint,isnotempty(account_fingerprint)), Workspaces=dcountif(workspace_fingerprint,isnotempty(workspace_fingerprint)), Visitors=dcountif(anonymous_fingerprint,isnotempty(anonymous_fingerprint)), First_seen=min(todatetime(_time)), Last_seen=max(todatetime(_time)) by Stage
| sort by Stage asc
"""
REWARD_ACTIONS_QUERY=CUSTOMER_CONSOLE+"""| where event in ('acquisition.social_reward_clicked','acquisition.social_reward_claimed')
| summarize Clicks=countif(event=='acquisition.social_reward_clicked'), Clicking_accounts=dcountif(account_fingerprint,event=='acquisition.social_reward_clicked' and isnotempty(account_fingerprint)), Grants=countif(event=='acquisition.social_reward_claimed'), Granted_workspaces=dcountif(workspace_fingerprint,event=='acquisition.social_reward_claimed' and isnotempty(workspace_fingerprint)) by reward_action
| sort by Clicks desc
"""
INTERNAL_QUERY=CONSOLE_EVENTS+"""| summarize Records=count(), Internal_tagged=countif(internal_tagged), Untagged=countif(not(internal_tagged)) by event
| sort by event asc
"""

ONBOARDING=ONBOARDING_SOURCE+"""
| extend attempt_id=tostring(column_ifexists('attempt_id','')), failure_reason=tostring(column_ifexists('failure_reason','')), http_status=tolong(column_ifexists('http_status',0)), elapsed_ms=tolong(column_ifexists('elapsed_ms',0))
| where isnotempty(attempt_id)
| summarize _time=min(_time) by event_id, event, anonymous_fingerprint, attempt_id, failure_reason, http_status, elapsed_ms, utm_source, utm_medium, utm_campaign, landing_path
| extend _time=todatetime(_time)
"""+FILTER
ATTEMPTS=ONBOARDING+"""
| summarize Starts=countif(event=='acquisition.onboarding_call_started'), Successes=countif(event=='acquisition.onboarding_call_succeeded'), Failures=countif(event=='acquisition.onboarding_call_failed'), Started_at=minif(_time,event=='acquisition.onboarding_call_started') by anonymous_fingerprint, attempt_id
| extend Matched_success=Starts>0 and Successes>0 and Failures==0, Matched_failure=Starts>0 and Failures>0 and Successes==0
| extend Complete=Matched_success or Matched_failure, Missing_outcome=Starts>0 and Successes==0 and Failures==0
"""
GATEWAY=source('growth.gateway_attempt')+"""
| extend paired=tobool(column_ifexists('paired',false)), gateway_outcome=tostring(column_ifexists('gateway_outcome','')), route=tostring(column_ifexists('route','')), http_status=tolong(column_ifexists('http_status',0)), started_at=tostring(column_ifexists('started_at','')), finished_at=tostring(column_ifexists('finished_at','')), billing_account_fingerprint=tostring(column_ifexists('billing_account_fingerprint',''))
| summarize arg_max(exported_at, _time, paired, gateway_outcome, route, http_status, started_at, finished_at, account_fingerprint, billing_account_fingerprint) by event_id
"""


def experiment_query():
    return JOURNEY+"""
| where experiment_id=='onboarding_first_call_v1' and experiment_cell_id in ('run_request','get_answer')
| extend exposed=todatetime(experiment_exposed_at)
| summarize Assigned_accounts=countif(has_signup), Exposed_accounts=countif(isnotnull(exposed)), Activated_after_exposure=countif(isnotnull(exposed) and activated>=exposed), Purchasers_after_exposure=countif(isnotnull(exposed) and paid>=exposed) by experiment_id, experiment_cell_id
| extend Activation_pct=iff(Exposed_accounts>0,round(100.0*Activated_after_exposure/Exposed_accounts,2),real(null)), Purchase_pct=iff(Exposed_accounts>0,round(100.0*Purchasers_after_exposure/Exposed_accounts,2),real(null))
| sort by experiment_id asc, experiment_cell_id asc
"""


def onboarding_query():
    return ATTEMPTS+"""
| summarize Started_attempts=countif(Starts>0), Matched_completed=countif(Complete), Visible_answer_successes=countif(Matched_success), Failures=countif(Matched_failure), Pending=countif(Missing_outcome and todatetime(Started_at)>ago(5m)), Missing_outcome_5m=countif(Missing_outcome and todatetime(Started_at)<=ago(5m)), Orphan_outcomes=countif(Starts==0), Conflicting_outcomes=countif(Successes>0 and Failures>0)
| extend Success_pct=iff(Matched_completed>0,round(100.0*Visible_answer_successes/Matched_completed,2),real(null)), Failure_pct=iff(Matched_completed>0,round(100.0*Failures/Matched_completed,2),real(null))
"""


def funnel_query():
    return JOURNEY+"""
| summarize engaged_n=countif(has_engaged), signup_n=countif(signup_after_engaged), activated_n=countif(signup_after_engaged and active_after_signup), all_signups=countif(has_signup), all_activated=countif(active_after_signup), buyers=countif(paid_after_signup), eligible_return=countif(active_after_signup and datetime_diff('day',now(),signup)>=7), returning=countif(active_after_signup and isnotnull(returned) and returned>=activated and returned>=signup+7d)
| extend steps=pack_array(
bag_pack('Step','01 Tagged engagement','Reached',engaged_n,'Base',engaged_n,'From','Observed engaged visitors'),
bag_pack('Step','02 Signup','Reached',signup_n,'Base',engaged_n,'From','Tagged engagement'),
bag_pack('Step','03 First successful API call','Reached',activated_n,'Base',signup_n,'From','Engaged then signup'),
bag_pack('Step','04 Purchase branch','Reached',buyers,'Base',all_signups,'From','All observed signups'),
bag_pack('Step','05 Return-use branch','Reached',returning,'Base',eligible_return,'From','Activated signup cohorts aged 7+ days'))
| mv-expand steps
| project Step=tostring(steps.Step), Reached=tolong(steps.Reached), Eligible=tolong(steps.Base), From=tostring(steps.From)
| extend Conversion_percent=iff(Eligible>0,round(100.0*Reached/Eligible,2),real(null)), Dropoff=Eligible-Reached
| sort by Step asc
"""


def by_dimension(dim):
    return JOURNEY+f"""
| summarize Engaged=countif(has_engaged), Signups=countif(has_signup), Activated=countif(active_after_signup), Purchasers=countif(paid_after_signup), Purchased_USD=sum(purchase_microdollars)/1000000.0 by {dim}
| extend Signup_to_activation_pct=iff(Signups>0,round(100.0*Activated/Signups,2),real(null)), Signup_to_purchase_pct=iff(Signups>0,round(100.0*Purchasers/Signups,2),real(null))
| sort by Activated desc, Signups desc | take 40
"""


def filter_chart():
    filters=[]
    for key,label in [('source_filter','Source'),('medium_filter','Channel / medium'),('campaign_filter','Campaign'),('landing_filter','Landing page'),('visitor_filter','Visitor fingerprint')]:
        filters.append({'active':True,'id':key,'name':label,'type':'search','selectType':'list','options':[{'default':True,'key':'All','value':''}],'apl':{'apl':'','queryOptions':{}}})
    filters.append({'active':True,'id':'age_days','name':'Minimum cohort age','type':'select','selectType':'list','options':[{'default':True,'key':'All ages','value':'0'},{'key':'7+ days','value':'7'},{'key':'14+ days','value':'14'}],'apl':{'apl':'','queryOptions':{}}})
    return {'id':str(uuid.uuid4()),'name':'Filter journeys and sources','type':'SmartFilter','filters':filters,'query':{'apl':'','queryOptions':{}},'numSeries':1,'logo':'','logoDark':''}


def dashboard(uid,name,description,panels):
    charts=[filter_chart()]
    layout=[{'i':charts[0]['id'],'x':0,'y':0,'w':12,'h':2,'minW':4,'minH':1}]
    y=2
    for title,kind,apl,width in panels:
        cid=str(uuid.uuid5(uuid.NAMESPACE_URL,uid+title))
        # Axiom's interactive editor treats blank lines as query boundaries.
        # Keep one contiguous query and explicitly select its entire program.
        program='\n'.join(line for line in (DECL+apl).splitlines() if line.strip())
        selection={'startLineNumber':1,'startColumn':1,'endLineNumber':len(program.splitlines()),'endColumn':len(program.splitlines()[-1])+1}
        chart={'id':cid,'name':title,'type':kind,'datasetId':DATASET,'numSeries':1,
            'query':{'apl':program,'queryOptions':{'datasets':DATASET,'editorContent':program,'selection':json.dumps(selection),'containsTimeFilter':'false','quickRange':'30d'}},
            'modified':int(dt.datetime.now(dt.UTC).timestamp()*1000)}
        if kind=='Statistic':
            chart.update(showChart=False,colorScheme='Blue')
        charts.append(chart)
        h=3 if kind=='Statistic' else 7
        if title.startswith('Data freshness'):
            h=2
        elif title.startswith('Ordered funnel'):
            h=5
        x=0
        if width==6 and len(layout)>1:
            prior=layout[-1]
            if prior['w']==6 and prior['x']==0 and prior['h']==h:
                x,y=6,prior['y']
        layout.append({'i':cid,'x':x,'y':y,'w':width,'h':h,'minW':3,'minH':min(3,h)})
        y+=h
    return {'uid':uid,'dashboard':{'uid':uid,'name':name,'description':description,'owner':'X-AXIOM-EVERYONE',
        'schemaVersion':2,'refreshTime':300,'timeWindowStart':'qr-now-30d','timeWindowEnd':'qr-now',
        'charts':charts,'layout':layout,'datasets':[DATASET]},'overwrite':False}


def build():
    freshness=('Data freshness: stale after 15 minutes','Table',FRESH,12)
    return [
      dashboard('tr-growth-funnel-v1','TR Growth | Conversion Funnel',
        'Continuously refreshed cohorts of pseudonymous visitors, not total people. First step is a recorded 1.5s engagement, not every first visit. Purchase and 7+ day return are branches, not mandatory linear steps. Conversion timestamps must be ordered. Age filter compares mature cohorts. Source gaps and cookie resets remain gaps. Automatic incremental refresh every five minutes. Browser attribution is missing Aug 23 15:56 UTC to Sep 4 18:52 UTC; missing visits are not zero traffic. Usage and conversions remain available. Console panels exclude internal-tagged traffic only (no QA account list exists); grants count workspaces, not accounts, and only attributed ones.',[
        freshness,
        ('API Keys page views by account device (multiple categories include unknown)','Table',DEVICE_QUERY,12),
        ('Social rewards stages: page views, impressions, opens, clicks and grants are separate records','Table',REWARDS_QUERY,12),
        ('Reward actions: clicks are not verified follows; grants are server-confirmed credit for attributed workspaces only','Table',REWARD_ACTIONS_QUERY,12),
        ('Internal-tagged console records excluded above (utm_medium=internal or utm_source=test); no staff account list exists','Table',INTERNAL_QUERY,12),
        ('Daily event coverage: missing visits are not zero traffic','Table',EVENTS+" | summarize Engagement_events=countif(event=='acquisition.landing_engaged'), Signup_events=countif(event=='acquisition.signup_completed'), Activation_events=countif(event=='acquisition.first_successful_api_call'), Purchase_events=countif(event=='acquisition.credit_purchase_completed') by Day=bin(_time,1d) | extend Browser_coverage=case(Day>=datetime(2026-08-24) and Day<datetime(2026-09-04),'Missing visitor attribution',Day==datetime(2026-08-23) or Day==datetime(2026-09-04),'Partial visitor attribution','Observed records') | sort by Day desc",12),
        ('Ordered funnel and conversion percentages','Table',funnel_query(),12),
        ('Welcome test: matched attempts only (browser-reported, not all API traffic)','Table',onboarding_query(),12),
        ('GCP pre-activation HTTP attempts: 200 is not completed inference','Table',GATEWAY+" | summarize Attempts=count(), Matched=countif(paired), Http_errors=countif(paired and http_status>=400), Missing_start=countif(gateway_outcome=='missing_start'), Missing_end=countif(gateway_outcome=='pending'), Conflicting=countif(gateway_outcome=='conflicting') | extend Http_error_pct=iff(Matched>0,round(100.0*Http_errors/Matched,2),real(null))",12),
        ('Gateway and billing-owner feed freshness','Table',source('growth.sync_completed')+" | extend gateway_status=tostring(column_ifexists('gateway_status','not enabled')), gateway_observed_through=tostring(column_ifexists('gateway_observed_through','')), billing_owners_observed_through=tostring(column_ifexists('billing_owners_observed_through','')), billing_owner_status=tostring(column_ifexists('billing_owner_status','not enabled')) | summarize arg_max(_time, gateway_status, gateway_observed_through, billing_owners_observed_through, billing_owner_status) | project Gateway_status=gateway_status, Gateway_through=todatetime(gateway_observed_through), Billing_owner_status=billing_owner_status, Billing_owner_snapshot=todatetime(billing_owners_observed_through)",12),
        ('GCP gateway rejections by route and HTTP status','Table',GATEWAY+" | where http_status>=400 | summarize Attempts=count(), Matched=countif(paired), Linked_accounts=dcountif(account_fingerprint,isnotempty(account_fingerprint)) by route, http_status | sort by Attempts desc",12),
        ('Observed first gateway attempts before activation: prospective GCP coverage','Table',JOURNEY+" | summarize Signups=countif(has_signup), Observed_attempts=countif(isnotempty(first_gateway_attempt_at)), Observed_http_failures=countif(isnotempty(first_gateway_http_error_at)), Activated_with_start=countif(active_after_signup and isnotempty(first_gateway_attempt_at)) | extend Attempt_to_activation_pct=iff(Observed_attempts>0,round(100.0*Activated_with_start/Observed_attempts,2),real(null))",12),
        ('Welcome test failures: reason and HTTP status','Table',ONBOARDING+" | where event=='acquisition.onboarding_call_failed' | summarize Attempts=count() by failure_reason, http_status | sort by Attempts desc",12),
        ('Legacy welcome clicks: unpaired, not an API failure rate','Table',EVENTS+" | where event in ('acquisition.first_call_started','acquisition.first_call_failed') | summarize Events=count(), Visitors=dcount(anonymous_fingerprint) by event",12),
        ('Observed signup visitors','Statistic',JOURNEY+' | summarize Signups=countif(has_signup)',6),
        ('Signup to activation (%)','Statistic',JOURNEY+' | summarize S=countif(has_signup), A=countif(active_after_signup) | project Activation_pct=iff(S>0,round(100.0*A/S,2),real(null))',6),
        ('Signup to purchase (%)','Statistic',JOURNEY+' | summarize S=countif(has_signup), P=countif(paid_after_signup) | project Paid_pct=iff(S>0,round(100.0*P/S,2),real(null))',6),
        ('Observed credit purchases (USD, not revenue)','Statistic',EVENTS+" | where event=='acquisition.credit_purchase_completed' | summarize Credit_purchase_USD=sum(amount_microdollars)/1000000.0",6),
        ('Signup cohorts: activation and paid conversion','Table',JOURNEY+' | where has_signup | summarize Signups=count(), Activated=countif(active_after_signup), Buyers=countif(paid_after_signup) by Signup_day=bin(signup,1d) | extend Activated_pct=round(100.0*Activated/Signups,2), Paid_pct=round(100.0*Buyers/Signups,2) | sort by Signup_day desc',12),
        ('All tagged actions over time','TimeSeries',EVENTS+' | summarize Events=count() by bin(_time,1d), event',12),
        ('Onboarding and payment moments','Table',EVENTS+' | summarize Events=count(), Visitors=dcount(anonymous_fingerprint), Last_seen=max(_time) by event | extend Last_seen=todatetime(Last_seen) | sort by Visitors desc',12),
      ]),
      dashboard('tr-growth-attribution-v1','TR Growth | Channels and Content',
        'Source is utm_source; channel is utm_medium. landing_path is the last tagged campaign landing at the event, not the immediately preceding page. First touch may be the first retained event; inspect its basis. Referrer is hostname only. Missing historic paths remain (other). Purchases are credit top-ups, not recognized revenue. No customer data is sent to ad platforms. Browser attribution is missing Aug 23 15:56 UTC to Sep 4 18:52 UTC.',[
        freshness,
        ('Channels driving activation and purchases','Table',by_dimension('utm_medium'),12),
        ('Sources driving activation and purchases','Table',by_dimension('utm_source, utm_medium'),12),
        ('Landing content at signup','Table',by_dimension('landing_path'),12),
        ('Campaign and creative outcomes','Table',by_dimension('utm_source, utm_campaign, creative_id'),12),
        ('Onboarding experiment: exposed accounts, not assigned visitors','Table',experiment_query(),12),
        ('First source versus latest tagged source','Table',JOURNEY+' | summarize Visitors=count(), Signups=countif(has_signup), Activated=countif(active_after_signup), Purchasers=countif(paid_after_signup) by first_source, last_source, first_touch_basis | sort by Signups desc | take 40',12),
        ('Content carried by each conversion event','Table',EVENTS+" | where event in ('acquisition.signup_completed','acquisition.first_successful_api_call','acquisition.credit_purchase_completed') | summarize Visitors=dcount(anonymous_fingerprint), Events=count() by event, landing_path, utm_source, utm_campaign | sort by Visitors desc | take 60",12),
        ('Pages by device: visitors, engaged and sign-in opens on that page','Table',PAGES_QUERY,12),
        ('Clicks by page, section and destination','Table',CLICKS_QUERY,12),
        ('Referring domains','Table',by_dimension('referrer_domain'),12),
        ('Tag and content coverage','Table',JOURNEY+" | summarize Journeys=count(), Known_source=countif(utm_source!='(unknown)'), Named_campaign=countif(isnotempty(utm_campaign)), Known_landing=countif(landing_path !in ('(other)','(unknown)')), Stored_first_touch=countif(first_touch_basis=='stored_cookie') | extend Tagged_campaign_pct=round(100.0*Named_campaign/Journeys,1), Known_landing_pct=round(100.0*Known_landing/Journeys,1)",12),
      ]),
      dashboard('tr-growth-journeys-v1','TR Growth | Journey Explorer',
        'Paste a full anonymous_fingerprint in Visitor fingerprint to see chronological observed actions and linked workspace usage. Anonymous IDs are browser-cookie pseudonyms; account/workspace fingerprints are distinct. A workspace may represent multiple people. No prompts, outputs, names or full emails. Timeline omits recovered history.* duplicates and is not a complete clickstream. Last tagged landing is not LAST PAGE.',[
        freshness,
        ('Find a visitor and their conversion milestones','Table',JOURNEY+' | project anonymous_fingerprint, utm_source, utm_medium, utm_campaign, landing_path, first_observed_at, signup_completed_at, first_successful_api_call_at, credit_purchase_completed_at, retained_api_usage_7d_at, last_observed_at | sort by last_observed_at desc | take 100',12),
        ('Chronological tagged actions (first 300 matches)','Table',EVENTS+' | project Occurred_at=todatetime(_time), anonymous_fingerprint, event, utm_source, utm_medium, utm_campaign, creative_id, landing_path, referrer_domain, amount_microdollars | sort by Occurred_at asc | take 300',12),
        ('Welcome test attempts and outcomes','Table',ONBOARDING+' | project Occurred_at=todatetime(_time), anonymous_fingerprint, attempt_id, event, http_status, failure_reason, elapsed_ms | sort by Occurred_at desc | take 100',12),
        ('Linked daily token consumption','Table',USAGE+' | project Day=todatetime(_time), anonymous_fingerprint, marketing_workspace_fingerprint, identity_link_status, model, provider, successful_calls, input_tokens, output_tokens, usage_microdollars | sort by Day desc | take 100',12),
        ('Identity links and coverage','Table',JOURNEY+" | summarize Journeys=count(), Account_link=countif(isnotempty(account_fingerprint)), Workspace_link=countif(isnotempty(workspace_fingerprint) or isnotempty(marketing_workspace_fingerprint)), With_usage=countif(linked_usage_days>0) | extend Workspace_link_pct=round(100.0*Workspace_link/Journeys,1)",12),
      ]),
      dashboard('tr-growth-usage-v1','TR Growth | Daily Active and Tokens',
        'GCP ClickHouse organic successful-generation snapshots; synthetic probes excluded. Active workspaces, not individual-person DAU. Known workspaces only in activity counts; unlinked usage retained. UTC daily buckets; current day partial. Input includes cache reads where present; no separate cache split in this source. Other-cloud coverage and internal staff exclusions are not established. Cost is usage metadata, not cash revenue. Automatic incremental refresh every five minutes; check freshness.',[
        freshness,
        ('Daily active workspaces (known IDs)','TimeSeries',USAGE+" | where isnotempty(marketing_workspace_fingerprint) | summarize by _time, marketing_workspace_fingerprint | summarize Active_workspaces=count() by bin(_time,1d)",12),
        ('Daily input and output tokens','TimeSeries',USAGE+' | summarize Input_tokens=sum(input_tokens), Output_tokens=sum(output_tokens) by bin(_time,1d)',12),
        ('Daily successful generations and usage cost','Table',USAGE+' | summarize Successful_generations=sum(successful_calls), Input_tokens=sum(input_tokens), Output_tokens=sum(output_tokens), Usage_USD=sum(usage_microdollars)/1000000.0 by Day=bin(_time,1d) | sort by Day desc',12),
        ('Models and providers used','Table',USAGE+' | summarize Calls=sum(successful_calls), Input_tokens=sum(input_tokens), Output_tokens=sum(output_tokens), Usage_USD=sum(usage_microdollars)/1000000.0 by model, provider | sort by Calls desc | take 40',12),
        ('Source to downstream token consumption','Table',USAGE+' | summarize Calls=sum(successful_calls), Tokens=sum(input_tokens)+sum(output_tokens), Usage_USD=sum(usage_microdollars)/1000000.0 by utm_source, utm_medium, identity_link_status | sort by Calls desc',12),
        ('Current billing-owner source: not historical caller identity','Table',USAGE+" | summarize Accounts=dcountif(billing_account_fingerprint,isnotempty(billing_account_fingerprint)), Tokens=sum(input_tokens)+sum(output_tokens), Calls=sum(successful_calls) by billing_source, billing_identity_basis | sort by Tokens desc",12),
        ('Current billing-owner linkage coverage','Table',USAGE+" | summarize Rows=count(), Linked_rows=countif(isnotempty(billing_account_fingerprint)), Tokens=sum(input_tokens)+sum(output_tokens), Linked_tokens=sumif(input_tokens+output_tokens,isnotempty(billing_account_fingerprint)) | extend Row_coverage_pct=iff(Rows>0,round(100.0*Linked_rows/Rows,2),real(null)), Token_coverage_pct=iff(Tokens>0,round(100.0*Linked_tokens/Tokens,2),real(null))",12),
        ('Usage linkage: do not hide unattributed traffic','Table',USAGE+' | summarize Aggregate_rows=count(), Calls=sum(successful_calls), Input_tokens=sum(input_tokens), Output_tokens=sum(output_tokens) by identity_link_status | sort by Calls desc',12),
        ('Frequency of use by workspace','Table',USAGE+" | where isnotempty(marketing_workspace_fingerprint) | summarize Active_days=dcount(_time), Calls=sum(successful_calls), Input_tokens=sum(input_tokens), Output_tokens=sum(output_tokens), Last_call=max(todatetime(last_call_at)) by marketing_workspace_fingerprint | extend Last_call=todatetime(Last_call) | sort by Calls desc | take 100",12),
      ]),
    ]


RAW_INPUTS = {
    **{f'acquisition shard {i}': shard for i, shard in enumerate(EVENT_SHARDS)},
    'onboarding': ONBOARDING_SOURCE,
    **{event: source(event) for event in (
        'growth.journey', 'growth.daily_usage', 'growth.gateway_attempt', 'growth.sync_completed',
    )},
}


def validate_inputs(dashboards, end):
    # Refuse a new, unbudgeted scan, including a new leg of a union.
    for document in dashboards:
        for chart in document['dashboard']['charts']:
            unchecked = chart['query']['apl']
            for prefix in RAW_INPUTS.values():
                unchecked = unchecked.replace(prefix+' |', ' |').replace(prefix+'\n|', '\n|')
            if TABLE in unchecked:
                raise ValueError('Unbudgeted data source in '+chart['name'])

    counts = {}
    # Count the union only after each raw input has passed its own bound.
    for label, apl in {**RAW_INPUTS, 'deduplicated acquisition union': EVENT_UNION}.items():
        result = query(apl+' | summarize Rows=count()', end=end)
        count = result['tables'][0]['columns'][0][0]
        if type(count) is not int or not 0 <= count < INPUT_LIMIT:
            raise ValueError(f'Input bound failed for {label}: {count!r} (limit {INPUT_LIMIT})')
        counts[label] = count
    return counts


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--publish',action='store_true')
    parser.add_argument('--validate',action='store_true')
    args=parser.parse_args()
    dashboards=build()
    Path('dashboard-definitions.json').write_text(json.dumps(dashboards,indent=2))
    failures=[]
    validations=[]
    if args.validate or args.publish:
        from scripts.axiom_growth.validate_onboarding import validate, validate_console
        validate()
        print('PASS matched-attempt APL arithmetic fixture',flush=True)
        validate_console()
        print('PASS console reward stage and filter APL fixture',flush=True)
        end=dt.datetime.now(dt.UTC).isoformat()
        inputs=validate_inputs(dashboards,end)
        print('PASS bounded inputs '+json.dumps(inputs),flush=True)
        for document in dashboards:
            for chart in document['dashboard']['charts']:
                apl=chart['query']['apl']
                if not apl:
                    continue
                try:
                    result=query(apl,end=end)
                    counts=[len(t['columns'][0]) if t['columns'] else 0 for t in result['tables']]
                    validations.append({'dashboard':document['uid'],'chart':chart['name'],'rows':sum(counts),'partial':False,'estimated':False})
                    print('PASS '+chart['name']+' '+str(counts),flush=True)
                except urllib.error.HTTPError as exc:
                    error=exc.read().decode()[:1500]
                    failures.append({'chart':chart['name'],'error':error})
                    print('FAIL '+chart['name']+' '+error,flush=True)
                except ValueError as exc:
                    failures.append({'chart':chart['name'],'error':str(exc)})
                    print('FAIL '+chart['name']+' '+str(exc),flush=True)
        Path('query-validation.json').write_text(json.dumps({'through':end,'inputs':inputs,'passed':validations,'failed':failures},indent=2))
        if failures:
            raise SystemExit('Dashboard publication blocked by query failures')
    if args.publish:
        existing={r['uid']:r for r in api('GET','/v2/dashboards')}
        published=[]
        for document in dashboards:
            prior=existing.get(document['uid'])
            if prior:
                document['version']=prior['version']
                response=api('PUT','/v2/dashboards/uid/'+prior['uid'],document)
            else:
                response=api('POST','/v2/dashboards',document)
            published.append(response)
            print(json.dumps({'name':document['dashboard']['name'],'result':response.get('status'),'id':response.get('dashboard',{}).get('id')}),flush=True)
        Path('published-dashboards.json').write_text(json.dumps(published,indent=2))


if __name__=='__main__':
    main()
