"""Masked PPO on the online posterior. Policy and rewards never get a reference volume."""
from pathlib import Path
import numpy as np
import torch
from scipy.spatial.distance import cdist
from learning.actor import Actor
from learning.ppo import optimize
from learning.detail import TRAIN
from dataset.build import block
from online.policy import SCALE

OUT=Path('results/v3')

class Policy(Actor):
    def __init__(self):
        super().__init__(13)
    def forward(self,x,mask):
        logits,value=super().forward(x,mask)
        # Gain is the integral of the local variance decrease under current saliency.
        logits=2.5*torch.tanh(logits/2.5)+3*x[...,0]+.5*x[...,1]
        return logits.masked_fill(~mask,-1e8),value

class Sensor:
    def __init__(self,d,pattern='v2_map*.npz'):
        files = sorted(d.glob(pattern))
        if not files:
            files = sorted(d.glob('map*.npz'))
        self._radio=np.stack([np.load(f)['rss_dbm'] for f in files])
    def __call__(self,ids,p):
        return self._radio[ids,:,*p.T]

class Environment:
    def __init__(self,i,sensor=None,device='cuda',balanced=False):
        self.balanced=balanced
        d,s=block(i)
        self.space=s
        self.sensor=sensor if sensor is not None else Sensor(d)
        self.budget=round(len(s.nodes)*.05)
        self.device=device
        self.adj=np.zeros((len(s.nodes),6),int)
        for j in range(len(s.nodes)):
            ids=s.graph[j].indices
            self.adj[j]=j
            self.adj[j,:len(ids)]=ids
        z=s.nodes[:,0]
        coords=s.nodes*SCALE
        dist=cdist(coords,coords)/19
        self.kernel=torch.tensor((1+dist)*np.exp(-dist),device=device,dtype=torch.float32)
        self.focus=torch.tensor(np.select([z<=14,z==20],[5.,2.3],default=.7),device=device,dtype=torch.float32)

        if balanced:
            self.focus=torch.tensor(np.select([z<=14,z==20,z==26],[1.35,2.2,1.5],default=.9),device=device,dtype=torch.float32)

    @torch.no_grad()
    def fly(self,model,start,ids,training):
        nodes=self.space.nodes
        pos=start.copy()
        prev=pos.copy()
        b=len(start); n=len(nodes)
        row=np.arange(b)
        dev=self.device
        idx=torch.arange(b,device=dev)
        seen=np.zeros((b,n),bool)
        mean=torch.zeros((b,n,3),device=dev)
        variance=torch.ones((b,n),device=dev)
        columns=torch.empty((b,n,self.budget),device=dev)
        data=[];path=[];samples=[]
        for t in range(self.budget):
            p=nodes[pos]
            obs=self.sensor(ids,p)
            path.append(p.copy());samples.append(obs.copy())
            seen[row,pos]=True
            if t==self.budget-1:break
            near=self.adj[pos]
            legal=(near!=pos[:,None])&~seen[row[:,None],near]
            for r in np.flatnonzero(~legal.any(1)):
                queue=[pos[r]]; visited={pos[r]}
                for j in queue:
                    if not seen[r,j]:
                        near[r,0]=j;legal[r,0]=True;break
                    for k in self.adj[j]:
                        if k not in visited:visited.add(k);queue.append(k)
            y=torch.as_tensor(obs,dtype=torch.float32,device=dev)
            here=torch.as_tensor(pos,device=dev)
            nxt=torch.as_tensor(near,device=dev)
            ok=y.isfinite().all(1)
            if not t:mean[:]=torch.nan_to_num(y,nan=-60.)[:,None,:]
            u=columns[:,:,:t]
            k=self.kernel[here]
            if t:k=k-torch.bmm(u,u[idx,here,:,None]).squeeze(-1)
            sd=(variance[idx,here]+.045).sqrt()
            col=(k/sd[:,None])*ok[:,None]
            residual=(y-mean[idx,here]).nan_to_num()
            mean+=col[:,:,None]*(residual/sd[:,None])[:,None,:]
            variance=(variance-col.square()).clamp_min(0)
            columns[:,:,t]=col
            # Hot regions defined relative to each frequency's own running prediction.
            saliency=((mean-mean.mean(1,keepdim=True))/5).amax(-1).clamp(0,2)
            weight=self.focus*(1+1.6*saliency)
            if self.balanced:
                # Concentrate the posterior near surprising measurements, not just strong signals.
                surprise=(residual.abs().mean(1)/5).clamp(0,2)
                if not t:attention=torch.zeros_like(variance)
                attention=.86*attention+surprise[:,None]*self.kernel[here]
                weight=self.focus*(1+.55*saliency+.65*attention.clamp_max(2))
            u=columns[:,:,:t+1]
            cross=self.kernel[nxt]-torch.bmm(u[idx[:,None],nxt],u.transpose(1,2))
            uncertainty=variance[idx[:,None],nxt]
            decrease=cross.square()/(uncertainty[:,:,None]+.045)
            gain=(decrease*weight[:,None]).sum(-1)/55
            if self.balanced:
                # Below-roof samples are less reliable for inferring large-scale trends.
                gain=gain*torch.as_tensor(np.where(nodes[near,0]<=14,.66,1.),device=dev,dtype=torch.float32)
            relative=(mean[idx[:,None],nxt]-mean[idx,here,None])/6
            delta=(nodes[near]-p[:,None])*SCALE/9.375
            forward=((p-nodes[prev])*SCALE/9.375)[:,None]
            features=torch.cat([gain[...,None],saliency[idx[:,None],nxt,None],uncertainty[...,None],
                relative.clamp(-2,2),residual[:,None].expand(-1,6,-1).abs().clamp_max(10)/10],-1).cpu().numpy()
            geom=np.stack([nodes[near,0]/56,delta[:,:,0],(forward*delta).sum(2),
                           np.full_like(delta[:,:,0],t/self.budget)],-1)
            x=torch.tensor(np.concatenate([features,geom],2),dtype=torch.float32)
            mask=torch.tensor(legal)
            logits,_=model(x,mask)
            a=torch.multinomial(logits.softmax(-1),1).flatten() if training else logits.argmax(1)
            # Expected information gain computed before measuring next location.
            reward=x[row,a,0].clamp_max(4)-.025*x[row,a,10].abs()
            data.append((x,mask,a,reward))
            prev,pos=pos,near[row,a.numpy()]
        return data,np.stack(path,1),np.stack(samples,1)

if __name__=='__main__':
    torch.manual_seed(634)
    import sys
    balanced='balanced' in sys.argv
    envs=[Environment(i,balanced=balanced) for i in TRAIN]
    optimize(envs,Policy(),np.random.default_rng(634),96,'checkpoints/balanced.pt' if balanced else 'checkpoints/active.pt')
