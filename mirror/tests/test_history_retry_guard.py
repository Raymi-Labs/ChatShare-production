"""Run shipped scope logic against the observed history error DOM contract."""
import json
import re
import subprocess

from mirror import guard, policy


def test_only_exact_history_status_retry_is_reopened():
    helper = re.search(r'  function isHistoryRetry\(node\)\{.*?\n  \}', guard.SCRIPT, re.S)
    apply = re.search(r'  function applyScopes\(\)\{.*?\n  \}', guard.SCRIPT, re.S)
    click = re.search(r"  function stopClosedControl\(event\)\{.*?\n  \}", guard.SCRIPT, re.S)
    cases = [
        ['nav', 'status', 'false', '无法加载历史记录', '重试', True],
        ['nav', 'status', 'false', 'Unable to load history', 'Retry', True],
        ['nav', 'status', 'false', 'Unable to load history', 'Retry', True, 1, ''],
        ['nav', 'status', 'false', '项目无法加载', '重试', False],
        ['nav', 'status', 'false', '插件无法加载', 'Retry', False],
        ['nav', 'status', 'true', '无法加载历史记录', '重试', False],
        ['nav', 'alert', 'false', '无法加载历史记录', '重试', False],
        ['main', 'status', 'false', '无法加载历史记录', '重试', False],
        ['nav', 'status', 'false', '无法加载历史记录', '创建项目', False],
        ['nav', 'status', 'false', '无法加载历史记录 项目', '重试', False],
        ['nav', 'status', 'false', '无法加载历史记录', '重试', False, 2],
    ]
    script = r'''
    var cases=CASES, results=[];
    var ITEMS='button',scopes;
    var activeButton;
    function hosts(){return [{querySelectorAll:function(){return [activeButton];}}];}
    function labelOf(n){return n.textContent.trim();}
    var clickHandler, USER_CONTENT='a[href^="/c/"]';
    var document={addEventListener:function(kind,fn){clickHandler=fn;}};
    function scopeFor(){return scopes[0];}
    function noteFor(){return null;}
    function getComputedStyle(n){return {pointerEvents:n.style.getPropertyValue('pointer-events')||'none'};}
    HELPER
    APPLY
    CLICK
    clickHandler=stopClosedControl;
    cases.forEach(function(c){
      var attrs={title:'此功能未包含在当前套餐内'}, values={};
      var status={
        textContent:c[3]+(c.length>7?c[7]:' ')+c[4],
        getAttribute:function(k){return k==='role'?c[1]:k==='aria-busy'?c[2]:null;},
        querySelectorAll:function(){return c[6]===2?[button,{}]:[button];}
      };
      var button={tagName:'BUTTON',textContent:c[4],
        matches:function(s){return s==='button[type="button"]';},
        closest:function(s){return s===ITEMS?button:s==='nav'?(c[0]==='nav'?{}:null):
          s==='[role="status"]'?(c[1]==='status'?status:null):null;},
        getAttribute:function(k){return attrs[k]||null;},
        setAttribute:function(k,v){attrs[k]=v;},
        removeAttribute:function(k){delete attrs[k];},
        style:{getPropertyValue:function(k){return values[k]||'';},
          setProperty:function(k,v){values[k]=v;},removeProperty:function(k){delete values[k];}}
      };
      scopes=[['nav',[],'此功能未包含在当前套餐内',null]];
      activeButton=button;
      applyScopes();
      var opened=values['pointer-events']==='auto';
      var prevented=false;
      clickHandler({target:button,preventDefault:function(){prevented=true;},stopPropagation:function(){}});
      if(prevented===opened)throw Error('click backstop disagrees with scope opening');
      if(opened){
        if(attrs.title)throw Error('history retry retains misleading tooltip');
        status.textContent='项目无法加载 '+c[4];
        applyScopes();
        if(values['pointer-events']==='auto')throw Error('stale exemption survived status replacement');
      }
      results.push(opened);
    });
    console.log(JSON.stringify(results));
    '''.replace('CASES', json.dumps(cases)).replace('HELPER',helper.group() if helper else '').replace('APPLY',apply.group()).replace('CLICK',click.group())
    result = subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [c[5] for c in cases]
    sidebar = next(s for s in policy.FREE.scopes if s.css == 'nav')
    assert '重试' not in sidebar.allow and 'Retry' not in sidebar.allow
