import { test, expect } from '@playwright/test';

test('回收申请入口按状态校验并提交原因', async ({ page, context }) => {
  const user = { username: 'qa', display_name: '测试人员', role: 'editor', role_label: '资产登记人' };
  await context.addInitScript(u => { localStorage.setItem('assetrealm_token','test-token'); localStorage.setItem('assetrealm_user', JSON.stringify(u)); }, user);
  const base = { node:'test-node', source_host_id:1, source_host:'测试数据源', record_source:'sync', cpu:2, memory_mb:2048, disk_gb:20, power_state:'stopped', ip:'192.0.2.1', mac:null, net_kind:'pool', net_label:'测试', net_color:null, net_note:null, extra_ips:[], ip_source:null, created_at_pve:null, owner_type:'team', owner_object:'测试团队', owner_user_id:1, owner_user:'负责人', env:'test', importance:'normal', purpose:'测试', remark:null, plan_duration:'长期', expiry_date:null, missing_fields:[], registrar_id:null, registrar:null, has_credential:false, root_user:null, liveness:'powered_off', liveness_label:'离线', pwd_checked_at:null, first_seen_sync_at:null, missing_since:null, superseded_at:null, last_seen_sync_at:null, created_at:null, updated_at:null };
  const vms=[{...base,id:1,vmid:101,name:'回收测试机',asset_status:'stopped'}, {...base,id:2,vmid:102,name:'在用测试机',asset_status:'in_use'}, {...base,id:3,vmid:103,name:'已有申请机器',asset_status:'stopped'}];
  let submitted: unknown=null; const errors:string[]=[]; page.on('pageerror',e=>errors.push(e.message));
  await context.route('**/api/**', async route => {
    const request=route.request(), path=new URL(request.url()).pathname.replace(/^\/api/,'');
    if(path==='/recycle/items' && request.method()==='POST') { submitted=request.postDataJSON(); return route.fulfill({json:{id:7,vm_id:1}}); }
    const fixtures:Record<string,unknown>={'/auth/me':user,'/me/preferences':{},'/menus':[], '/vms':vms, '/recycle/permissions':{can_apply:true,can_manage:false}, '/recycle/vms/1/application':null, '/recycle/vms/3/application':{id:16,vm_id:3,application_reason:'已确认可删除',dispose_state:'pending',workflow_stage:'management_review'}, '/notifications/summary':{unread:0}, '/teams':[], '/users':[], '/projects':[], '/pve/hosts':[]};
    return Object.hasOwn(fixtures,path) ? route.fulfill({json:fixtures[path]}) : route.fulfill({json:[]});
  });
  await page.goto('/assets/virtual-machines');
  await expect(page.getByRole('button',{name:'申请回收 在用测试机'})).toBeDisabled();
  await page.getByRole('button',{name:'申请回收 回收测试机'}).click();
  const dialog=page.getByRole('dialog'); await expect(dialog.getByRole('button',{name:'提交申请'})).toBeDisabled();
  await dialog.getByLabel('回收原因').fill('用户确认不再使用');
  await dialog.getByRole('button',{name:'提交申请'}).click();
  await expect.poll(()=>submitted).toEqual({vm_id:1,note:'用户确认不再使用'});
  await expect(page.getByText('已为「回收测试机」提交回收申请')).toBeVisible();
  await page.getByRole('button',{name:'申请回收 已有申请机器'}).click();
  const existing=page.getByRole('dialog');
  await expect(existing.getByLabel('回收原因')).toHaveValue('已确认可删除');
  await expect(existing.getByLabel('回收原因')).toBeDisabled();
  await expect(existing.getByLabel('回收原因')).not.toBeFocused();
  await expect(existing.getByRole('button',{name:'提交申请'})).toBeVisible();
  await expect(existing.getByRole('button',{name:'提交申请'})).toBeDisabled();
  await expect(existing.locator('[aria-current=step]')).toContainText('管理组核实');
  expect(errors).toEqual([]);
});
