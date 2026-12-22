import {afterEach,expect,it,vi} from 'vitest';
import {cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react';
import AccessControl from '../components/AccessControl';
import {api} from '../api';
vi.mock('../api',()=>({api:{organizations:vi.fn(async()=>[]),createOrganization:vi.fn(),createTeam:vi.fn(),listCredentials:vi.fn(),changeCredential:vi.fn()}}));
afterEach(()=>{cleanup();vi.resetAllMocks();});
const row={subject:'robot',role:'agent',owner_id:'',agent_ids:['a'],version:2,active:true};
it('rotates a versioned credential and hides the one-time secret on request',async()=>{
  api.listCredentials.mockResolvedValue([row]);api.changeCredential.mockResolvedValue({credential:'synthetic-one-time-secret'});
  render(<AccessControl/>);
  fireEvent.click(await screen.findByRole('button',{name:'Rotate robot'}));
  await waitFor(()=>expect(api.changeCredential).toHaveBeenCalledWith({subject:'robot',action:'rotate',expected_version:2}));
  expect((await screen.findByLabelText('New credential')).textContent).toBe('synthetic-one-time-secret');
  fireEvent.click(screen.getByRole('button',{name:'Hide credential'}));
  expect(screen.queryByText('synthetic-one-time-secret')).toBeNull();
});
it('reports stale-version failures without showing a secret',async()=>{
  api.listCredentials.mockResolvedValue([row]);api.changeCredential.mockRejectedValue(new Error('Refresh metadata'));
  render(<AccessControl/>);fireEvent.click(await screen.findByRole('button',{name:'Revoke robot'}));
  expect((await screen.findByRole('alert')).textContent).toContain('Refresh metadata');
  expect(screen.queryByLabelText('New credential')).toBeNull();
});
it('prevents accidental self-rotation from discarding the only visible new key',async()=>{
  api.listCredentials.mockResolvedValue([row]);render(<AccessControl currentSubject="robot"/>);
  expect((await screen.findByRole('button',{name:'Rotate robot'})).disabled).toBe(true);
  expect(screen.getByRole('button',{name:'Revoke robot'}).disabled).toBe(true);
});

it('creates a team and issues a reviewer credential bound to its scope',async()=>{
  api.listCredentials.mockResolvedValue([]);
  api.organizations.mockResolvedValue([]);
  api.createOrganization.mockResolvedValue({organization_id:'org_1',name:'Alpha'});
  api.createTeam.mockResolvedValue({organization_id:'org_1',team_id:'orgteam:a',name:'Research'});
  api.changeCredential.mockResolvedValue({credential:'issued-once'});
  render(<AccessControl currentSubject="operator"/>);
  const org=screen.getByLabelText('New organization');
  await waitFor(()=>expect(org.closest("fieldset").disabled).toBe(false));
  fireEvent.change(org,{target:{value:'Alpha'}});
  fireEvent.click(screen.getByRole('button',{name:'Create organization'}));
  fireEvent.change(await screen.findByLabelText('New team in Alpha'),{target:{value:'Research'}});
  fireEvent.click(screen.getByRole('button',{name:'Create team'}));
  fireEvent.click(await screen.findByRole('button',{name:'Add member'}));
  expect(api.createTeam).toHaveBeenCalledWith('org_1','Research');
  expect(screen.getByLabelText('Owner scope').readOnly).toBe(true);
  expect(screen.queryByRole('option',{name:'admin'})).toBeNull();
  fireEvent.change(screen.getByLabelText('Subject'),{target:{value:'r1'}});
  fireEvent.click(screen.getByRole('button',{name:'Create credential'}));
  await screen.findByLabelText('New credential');
  expect(api.changeCredential).toHaveBeenCalledWith({subject:'r1',action:'create',expected_version:0,role:'reviewer',owner_id:'orgteam:a',agent_ids:[]});
});
