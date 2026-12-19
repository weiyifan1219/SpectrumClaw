"""Masked clipped PPO. No transmitter labels or unobserved RSS in the reward."""
import numpy as np
import torch
from learning.actor import World,Actor
from learning.urban import frozen,features
from dataset.build import block

class Episode:
    def __init__(self,i,mapper):
        d,s=block(i)
        self.space=s
        self.world=World(s)
        self.xyz=torch.from_numpy(features(d,s.nodes))
        self.mapper=mapper
        self.maps=np.stack([np.load(f)['rss_dbm'] for f in sorted(d.glob('map*.npz'))])
        self.budgets=np.rint(np.arange(1,6)*len(s.nodes)/100).astype(int)

    @torch.no_grad()
    def belief(self,path,samples,near):
        p=self.xyz[np.stack(path,1)]
        v=torch.as_tensor(np.stack(samples,1),dtype=torch.float32)
        pred,scale=self.mapper(p,v,self.xyz[near])
        rel=(pred-v[:,-1:]).nan_to_num()/8
        return torch.cat([scale[:,:,None]/4,rel.clamp(-3,3)],2).numpy()

    def fly(self,model,start,ids,training,feedback=True):
        def measure(p):
            return self.maps[ids,:,*p.T]
        return self.world.rollout(model,start,measure,training,self.budgets[-1]-1,
                                  self.belief if feedback else None)

def train():
    rng=np.random.default_rng(72)
    torch.manual_seed(72)
    mapper=frozen()
    envs=[Episode(i,mapper) for i in range(4)]
    model=Actor(14)
    optimize(envs,model,rng,80,'checkpoints/ppo.pt')

def optimize(envs,model,rng,epochs,checkpoint):
    opt=torch.optim.Adam(model.parameters(),lr=.003)
    for epoch in range(epochs):
        env=envs[epoch%len(envs)]
        n_maps = len(env.sensor._radio) if hasattr(env, 'sensor') and hasattr(env.sensor, '_radio') else 16
        z20 = np.where(env.space.nodes[:,0]==20)[0]
        pool = z20 if len(z20) >= n_maps else np.where(env.space.nodes[:,0]>=20)[0]
        start=rng.choice(pool,n_maps,False)
        data,_,_=env.fly(model,start,np.arange(n_maps),True)
        x,m,a,r=[torch.stack(t) for t in zip(*data)]
        x=x.flatten(0,1);m=m.flatten(0,1);a=a.flatten()
        with torch.no_grad():
            old,val=model(x,m)
            logp=torch.distributions.Categorical(logits=old).log_prob(a)
            v=val.reshape(r.shape)
            adv=r-v
            for j in reversed(range(len(data)-1)):
                adv[j]+=.95*(v[j+1]+.92*adv[j+1])
            ret=(v+adv).flatten()
            adv=(adv.flatten()-adv.mean())/(adv.std()+1e-6)
        for _ in range(4):
            logits,value=model(x,m)
            dist=torch.distributions.Categorical(logits=logits)
            ratio=(dist.log_prob(a)-logp).exp()
            objective=torch.minimum(adv*ratio,adv*ratio.clamp(.8,1.2))
            loss=-objective.mean()+.12*(value-ret).square().mean()-.01*dist.entropy().mean()
            opt.zero_grad();loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1)
            opt.step()
        if epoch%4==3: print(epoch+1,'reward',r.sum(0).mean().item(),'entropy',dist.entropy().mean().item(),flush=True)
    torch.save(model.state_dict(),checkpoint)
if __name__=='__main__':train()
