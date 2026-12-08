import { test, expect } from '@playwright/test';
test('已结束通知保留历史认领人并禁止手动投递', async ({page, context}) => {
 const user={username:'qa',display_name:'测试',role:'admin',role_label:'管理员'};
 await context.addInitScript(u=>{localStorage.setItem('assetrealm_token','test');localStorage.setItem('assetrealm_user',JSON.stringify(u));},user);
 const item={id:291,kind:'recycle',kind_label:'回收提醒',severity:'medium',title:'测试资产 待处置',detail:'回收原因：已确认可删除',target:'测试资产',vm_id:226,occurred_at:'2026-12-07 14:03:46',state:'closed',origin:'live',read:true,claimed_by:'系统管理员',claimed_at:'2026-12-07 14:35:18',email_status:'sent'};
 let posts=0;
 await context.route('**/api/**',async route=>{
  const req=route.request(),path=new URL(req.url()).pathname.replace(/^\/api/,'');
  if(req.method() !== 'GET') posts++;
  const data:Record<string,unknown>={'/auth/me':user,'/me/preferences':{},'/menus':[], '/notifications':{can_manage:true,station_enabled:true,counts:{total:1,unread:0,by_kind:{alert:0,due:0,recycle:1,todo:0},by_state:{open:0,claimed:0,resolved:0,closed:1},email_by_status:{}},pagination:{offset:0,limit:50,total:1,has_more:false},items:[item]},'/notifications/summary':{unread:0}};
  return route.fulfill({json:data[path]??{}});
 });
 await page.goto('/notifications');
 const card=page.locator('.notification-item').filter({hasText:'测试资产 待处置'});
 await expect(card).toContainText('系统管理员 历史认领人');
 await expect(card).not.toContainText('系统管理员 处理中');
 await expect(card.getByRole('button',{name:'手动投递'})).toBeDisabled();
 expect(posts).toBe(0);
});
